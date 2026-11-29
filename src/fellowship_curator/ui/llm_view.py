"""The LLM Parsing tab: drop in an image (or paste text), let the local model read the
events, fix anything it got wrong in the preview, then send them to the Review Queue.

Until a model is downloaded the tab shows Model setup instead; afterwards setup is one
button away.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PySide6.QtCore import (
    QBuffer,
    QDate,
    QIODevice,
    QItemSelectionModel,
    QMimeData,
    Qt,
    QThreadPool,
    QTimer,
    QTimeZone,
    Signal,
)
from PySide6.QtGui import (
    QDragEnterEvent,
    QDropEvent,
    QGuiApplication,
    QImage,
    QKeySequence,
    QPixmap,
    QResizeEvent,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QDateEdit,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from fellowship_curator.llm.drafts import DraftEvent, same_event, to_scraped
from fellowship_curator.llm.service import LlmService
from fellowship_curator.models import ScrapedEvent
from fellowship_curator.repository import Repository
from fellowship_curator.ui.llm_preview import (
    COST,
    LOCATION,
    START,
    TITLE,
    DraftDelegate,
    DraftTableModel,
)
from fellowship_curator.ui.llm_setup import SetupPage
from fellowship_curator.ui.style import size_columns, style_table
from fellowship_curator.ui.workers import BackgroundTask

log = logging.getLogger(__name__)

SOURCE_ID = "llm-parsing"
SOURCE_NAME = "LLM Parsing"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
_FALLBACK_TZ = "America/Chicago"


def _qdate(d: date) -> QDate:
    return QDate(d.year, d.month, d.day)


def local_zone() -> ZoneInfo:
    try:
        return ZoneInfo(bytes(QTimeZone.systemTimeZoneId().data()).decode())
    except (ZoneInfoNotFoundError, ValueError, UnicodeDecodeError):
        return ZoneInfo(_FALLBACK_TZ)


def _start_day(event: ScrapedEvent) -> date:
    return event.start.date() if isinstance(event.start, datetime) else event.start


def mark_duplicates(drafts: list[DraftEvent], repo: Repository) -> None:
    """Flag (and untick) drafts that look like events already in the queue or accepted."""
    existing: list[tuple[str, date, str]] = [
        (item.version.data.title, _start_day(item.version.data), "Review Queue")
        for item in repo.pending_queue()
    ] + [(a.data.title, _start_day(a.data), "Accepted list") for a in repo.accepted()]
    for draft in drafts:
        for title, day, where in existing:
            if same_event(draft.title, draft.start_date, title, day):
                draft.duplicate_of = f"Looks like “{title}”, already in the {where}"
                draft.include = False
                break


class _ImagePane(QScrollArea):
    """Shows the image being parsed, scaled to the pane's width."""

    def __init__(self) -> None:
        super().__init__()
        self._pixmap: QPixmap | None = None
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.label.setWordWrap(True)
        self.setWidget(self.label)
        self.setWidgetResizable(True)
        self.show_hint()

    def show_hint(self) -> None:
        self._pixmap = None
        self.label.setPixmap(QPixmap())
        self.label.setText(
            "<p style='margin-top:40px'>Drop an image of an event list here,<br>"
            "paste one with <b>Ctrl+V</b>, or click <b>Open image…</b></p>"
            "<p>Flyers, social media posts and screenshots of web pages all work.</p>"
        )

    def show_image(self, image: QImage) -> None:
        self._pixmap = QPixmap.fromImage(image)
        self.label.setText("")
        self._rescale()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._rescale()

    def _rescale(self) -> None:
        if self._pixmap is None or self._pixmap.isNull():
            return
        width = max(self.viewport().width() - 8, 100)
        self.label.setPixmap(self._pixmap.scaledToWidth(
            min(width, self._pixmap.width()), Qt.TransformationMode.SmoothTransformation))


class ParsePage(QWidget):
    open_setup = Signal()
    changed = Signal()
    status_message = Signal(str)

    def __init__(
        self,
        service: LlmService,
        repo: Repository,
        today: Callable[[], date] = date.today,
    ) -> None:
        super().__init__()
        self._service = service
        self._repo = repo
        self._image: bytes | None = None
        self._text: str | None = None
        self._task: BackgroundTask | None = None
        self._started = 0.0
        self._progress_text = ""
        self.setAcceptDrops(True)

        # -- input bar
        self.open_btn = QPushButton("Open image…")
        self.open_btn.clicked.connect(self._browse)
        self.paste_btn = QPushButton("Paste")
        self.paste_btn.setToolTip("Paste an image (or text) from the clipboard (Ctrl+V)")
        self.paste_btn.clicked.connect(self.paste)
        self.reference_edit = QDateEdit(_qdate(today()))
        self.reference_edit.setCalendarPopup(True)
        self.reference_edit.setDisplayFormat("ddd MMM d, yyyy")
        self.reference_edit.setToolTip(
            "Listings rarely give the year or full date. They're read as relative to this "
            "day; use the date the post or flyer was published."
        )
        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText("e.g. Chicago events IG, Nov list")
        self.source_edit.setToolTip("Optional. Noted in each event's details.")
        self.parse_btn = QPushButton("Parse")
        self.parse_btn.setDefault(True)
        self.parse_btn.clicked.connect(self.parse)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self._cancel)
        self.model_label = QLabel()
        self.setup_btn = QPushButton("Model setup…")
        self.setup_btn.clicked.connect(self.open_setup.emit)

        bar = QHBoxLayout()
        bar.addWidget(self.open_btn)
        bar.addWidget(self.paste_btn)
        bar.addSpacing(16)
        bar.addWidget(QLabel("Dates relative to:"))
        bar.addWidget(self.reference_edit)
        bar.addWidget(QLabel("Source:"))
        bar.addWidget(self.source_edit, 1)
        bar.addWidget(self.parse_btn)
        bar.addWidget(self.cancel_btn)
        bar.addSpacing(16)
        bar.addWidget(self.model_label)
        bar.addWidget(self.setup_btn)

        # -- left: what's being parsed
        self.image_pane = _ImagePane()
        self.text_view = QPlainTextEdit()
        self.text_view.setPlaceholderText("Pasted text to parse")
        self.input_stack = QStackedWidget()
        self.input_stack.addWidget(self.image_pane)
        self.input_stack.addWidget(self.text_view)

        # -- right: preview
        self.progress_label = QLabel()
        self.progress_label.setWordWrap(True)
        self.model = DraftTableModel(lambda: self.reference_date)
        self.table = QTableView()
        self.table.setModel(self.model)
        style_table(self.table)
        self.table.setItemDelegate(DraftDelegate(self.table))
        self.table.setEditTriggers(
            QTableView.EditTrigger.DoubleClicked | QTableView.EditTrigger.EditKeyPressed
            | QTableView.EditTrigger.AnyKeyPressed
        )
        size_columns(self.table, TITLE, {LOCATION: 180, COST: 80})
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._show_detail())
        self.model.dataChanged.connect(lambda *_: self._counts_changed())
        self.model.rowsInserted.connect(lambda *_: self._counts_changed())
        self.model.rowsRemoved.connect(lambda *_: self._counts_changed())
        self.model.modelReset.connect(self._counts_changed)
        delete = QShortcut(QKeySequence.StandardKey.Delete, self.table)
        delete.setContext(Qt.ShortcutContext.WidgetShortcut)
        delete.activated.connect(self._delete_rows)

        self.link_edit = QLineEdit()
        self.link_edit.setPlaceholderText("Optional link for the calendar entry")
        self.link_edit.textEdited.connect(lambda text: self._edit_selected("url", text))
        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setPlaceholderText("Optional notes for the calendar entry")
        self.notes_edit.setMaximumHeight(70)
        self.notes_edit.textChanged.connect(
            lambda: self._edit_selected("summary", self.notes_edit.toPlainText()))
        self.issues_label = QLabel()
        self.issues_label.setWordWrap(True)
        self.detail = QWidget()
        form = QFormLayout(self.detail)
        form.setContentsMargins(0, 0, 0, 0)
        form.addRow("Link:", self.link_edit)
        form.addRow("Notes:", self.notes_edit)
        form.addRow(self.issues_label)

        self.add_btn = QPushButton("Add row")
        self.add_btn.clicked.connect(self._add_row)
        self.duplicate_btn = QPushButton("Duplicate")
        self.duplicate_btn.setToolTip("Copy the selected rows, e.g. for an event on several dates")
        self.duplicate_btn.clicked.connect(self._duplicate_rows)
        self.delete_btn = QPushButton("Delete")
        self.delete_btn.clicked.connect(self._delete_rows)
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.clicked.connect(self._clear)
        self.blocked_label = QLabel()
        self.send_btn = QPushButton("Send to Review Queue")
        self.send_btn.clicked.connect(self.send)
        row_buttons = QHBoxLayout()
        for button in (self.add_btn, self.duplicate_btn, self.delete_btn, self.clear_btn):
            row_buttons.addWidget(button)
        row_buttons.addStretch(1)
        row_buttons.addWidget(self.blocked_label)
        row_buttons.addWidget(self.send_btn)

        hint = QLabel("Check each row against the image. Double-click a cell to fix it; "
                      "untick events you don't want. Red rows need fixing before sending.")
        hint.setWordWrap(True)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(self.progress_label)
        right_layout.addWidget(hint)
        right_layout.addWidget(self.table, 1)
        right_layout.addWidget(self.detail)
        right_layout.addLayout(row_buttons)

        splitter = QSplitter()
        splitter.addWidget(self.input_stack)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([500, 1100])

        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(splitter, 1)

        paste = QShortcut(QKeySequence.StandardKey.Paste, self)
        paste.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        paste.activated.connect(self._paste_shortcut)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self.refresh_model_label()
        self._update_buttons()
        self._show_detail()

    # ---- input --------------------------------------------------------------------------

    @property
    def reference_date(self) -> date:
        d = self.reference_edit.date()
        return date(d.year(), d.month(), d.day())

    def load_image_bytes(self, data: bytes, name: str = "") -> bool:
        image = QImage.fromData(data)
        if image.isNull():
            self.status_message.emit(f"Couldn't read {name or 'that'} as an image.")
            return False
        self._image, self._text = data, None
        self.image_pane.show_image(image)
        self.input_stack.setCurrentWidget(self.image_pane)
        if name:
            self.source_edit.setText(Path(name).stem)
        self._update_buttons()
        return True

    def load_text(self, text: str) -> None:
        self._image, self._text = None, text
        self.text_view.setPlainText(text)
        self.input_stack.setCurrentWidget(self.text_view)
        self._update_buttons()

    def load_file(self, path: Path) -> bool:
        try:
            data = path.read_bytes()
        except OSError as exc:
            self.status_message.emit(f"Couldn't open {path.name}: {exc}")
            return False
        return self.load_image_bytes(data, path.name)

    def _browse(self) -> None:
        patterns = " ".join(f"*{s}" for s in sorted(IMAGE_SUFFIXES))
        name, _ = QFileDialog.getOpenFileName(self, "Open image", "", f"Images ({patterns})")
        if name:
            self.load_file(Path(name))

    def _paste_shortcut(self) -> None:
        focus = QGuiApplication.focusObject()
        if isinstance(focus, (QLineEdit, QPlainTextEdit)) and focus is not self.text_view:
            focus.paste()  # normal paste into a text box (e.g. while editing a cell)
            return
        self.paste()

    def paste(self) -> None:
        clipboard = QGuiApplication.clipboard()
        self.load_mime(clipboard.mimeData())

    def load_mime(self, mime: QMimeData | None) -> bool:
        if mime is None:
            return False
        if mime.hasImage():
            image = QImage(mime.imageData())
            if not image.isNull():
                buffer = QBuffer()
                buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                image.save(buffer, "PNG")  # type: ignore[call-overload]  # stub says bytes; runtime wants str
                self.source_edit.clear()
                return self.load_image_bytes(bytes(buffer.data().data()))
        for url in mime.urls():
            path = Path(url.toLocalFile())
            if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file():
                return self.load_file(path)
        if mime.hasText() and mime.text().strip():
            self.load_text(mime.text())
            return True
        self.status_message.emit("Nothing to paste: copy an image or some text first.")
        return False

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime.hasImage() or any(
            Path(u.toLocalFile()).suffix.lower() in IMAGE_SUFFIXES for u in mime.urls()
        ):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        if self.load_mime(event.mimeData()):
            event.acceptProposedAction()

    # ---- parsing ------------------------------------------------------------------------

    def parse(self) -> None:
        if self.is_busy():
            return
        if self.input_stack.currentWidget() is self.text_view:
            self._text = self.text_view.toPlainText()
        if not self._image and not (self._text and self._text.strip()):
            self.status_message.emit("Open, paste or drop an image first.")
            return
        if reason := self._service.unavailable_reason():
            QMessageBox.information(self, "LLM Parsing", reason)
            return
        service, reference = self._service, self.reference_date
        image, text = self._image, self._text
        label = self.source_edit.text().strip()

        def work(cancel: threading.Event, progress: Callable[[str], None]) -> list[DraftEvent]:
            if image is not None:
                drafts = service.extract_image(image, reference, cancel, progress)
            else:
                drafts = service.extract_text(text or "", reference, cancel, progress)
            for draft in drafts:
                draft.source_label = label
            return drafts

        task = BackgroundTask(work, "LLM parse")
        task.signals.progress.connect(self._on_progress)
        task.signals.succeeded.connect(self._parsed)
        task.signals.failed.connect(self._failed)
        task.signals.cancelled.connect(lambda: self._finish("Cancelled."))
        task.signals.done.connect(self._task_done)
        self._task = task
        self._started = time.monotonic()
        self._on_progress("Starting…")
        self._timer.start()
        self._update_buttons()
        QThreadPool.globalInstance().start(task)

    def _on_progress(self, message: str) -> None:
        self._progress_text = message
        self._tick()

    def _tick(self) -> None:
        elapsed = int(time.monotonic() - self._started)
        self.progress_label.setText(f"{self._progress_text}  ({elapsed // 60}:{elapsed % 60:02d})")

    def _parsed(self, drafts: object) -> None:
        assert isinstance(drafts, list)
        mark_duplicates(drafts, self._repo)
        first_new = self.model.rowCount()
        self.model.append(drafts)
        seconds = time.monotonic() - self._started
        dupes = sum(1 for d in drafts if d.duplicate_of)
        flagged = sum(1 for d in drafts if d.problems())
        notes = []
        if dupes:
            notes.append(f"{dupes} look like events you already have (unticked)")
        if flagged:
            notes.append(f"{flagged} need fixing")
        extra = f"; {', '.join(notes)}" if notes else ""
        self._finish(f"Found {len(drafts)} events in {seconds:.0f} s{extra}.")
        if drafts:
            self.table.selectRow(first_new)
            self.table.scrollTo(self.model.index(first_new, 0))

    def _failed(self, error: str) -> None:
        self._finish("Parsing failed.")
        QMessageBox.warning(self, "Parsing failed", error)

    def _finish(self, message: str) -> None:
        self._timer.stop()
        self.progress_label.setText(message)

    def _task_done(self) -> None:
        self._task = None
        self._timer.stop()
        self._update_buttons()

    def _cancel(self) -> None:
        if self._task:
            self._task.cancel()
            self._progress_text = "Cancelling…"
            self._tick()

    def is_busy(self) -> bool:
        return self._task is not None

    def cancel_and_wait(self) -> None:
        if self._task:
            self._task.cancel()
            QThreadPool.globalInstance().waitForDone(15_000)

    # ---- preview editing ----------------------------------------------------------------

    def _selected_rows(self) -> list[int]:
        return sorted({i.row() for i in self.table.selectionModel().selectedRows()})

    def _show_detail(self) -> None:
        rows = self._selected_rows()
        single = len(rows) == 1
        self.detail.setEnabled(single)
        draft = self.model.draft(rows[0]) if single else None
        for widget in (self.link_edit, self.notes_edit):
            widget.blockSignals(True)
        self.link_edit.setText(draft.url if draft else "")
        self.notes_edit.setPlainText(draft.summary if draft else "")
        for widget in (self.link_edit, self.notes_edit):
            widget.blockSignals(False)
        issues = (draft.problems() + draft.warnings(self.reference_date)) if draft else []
        self.issues_label.setText("⚠ " + "  ·  ".join(issues) if issues else "")
        self._update_buttons()

    def _edit_selected(self, field: str, value: str) -> None:
        rows = self._selected_rows()
        if len(rows) == 1:
            setattr(self.model.draft(rows[0]), field, value)

    def _add_row(self) -> None:
        rows = self._selected_rows()
        row = rows[-1] + 1 if rows else self.model.rowCount()
        day = self.model.draft(rows[-1]).start_date if rows else self.reference_date
        self.model.insert(row, DraftEvent(start_date=day, source_label=self.source_edit.text()))
        self.table.selectRow(row)
        self.table.edit(self.model.index(row, TITLE))

    def _duplicate_rows(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        insert_at = rows[-1] + 1
        copies = [self.model.draft(r).copy() for r in rows]
        for offset, copy in enumerate(copies):
            copy.duplicate_of = ""
            self.model.insert(insert_at + offset, copy)
        selection = self.table.selectionModel()
        selection.clearSelection()
        for offset in range(len(copies)):
            selection.select(self.model.index(insert_at + offset, 0),
                             QItemSelectionModel.SelectionFlag.Select
                             | QItemSelectionModel.SelectionFlag.Rows)
        self.table.setCurrentIndex(self.model.index(insert_at, START))

    def _delete_rows(self) -> None:
        self.model.remove_rows(self._selected_rows())

    def _clear(self) -> None:
        if self.model.rowCount() and QMessageBox.question(
            self, "Clear", f"Remove all {self.model.rowCount()} rows from the preview?"
        ) != QMessageBox.StandardButton.Yes:
            return
        self.model.set_drafts([])
        self._image = self._text = None
        self.image_pane.show_hint()
        self.input_stack.setCurrentWidget(self.image_pane)
        self.progress_label.clear()
        self._update_buttons()

    def _counts_changed(self) -> None:
        self._show_detail()

    # ---- sending ------------------------------------------------------------------------

    def send(self) -> None:
        ready = [d for d in self.model.included() if not d.problems()]
        if not ready or self.model.blocked():
            return
        tz = local_zone()
        events = [to_scraped(d, tz) for d in ready]
        stats = self._repo.ingest(SOURCE_ID, events)
        sent = {id(d) for d in ready}
        self.model.remove_rows([r for r, d in enumerate(self.model.drafts) if id(d) in sent])
        self.status_message.emit(f"Sent {len(events)} events to the Review Queue: {stats}.")
        self.progress_label.setText(f"Sent {len(events)} events to the Review Queue ({stats}).")
        self.changed.emit()

    # ---- state --------------------------------------------------------------------------

    def refresh_model_label(self) -> None:
        settings = self._service.settings()
        spec = settings.model
        if spec and self._service.ready:
            where = settings.device_name or ("processor" if settings.device == "none"
                                             else settings.device)
            self.model_label.setText(f"{spec.display_name} on {where}")
        else:
            self.model_label.setText("No model set up")

    def _update_buttons(self) -> None:
        busy = self.is_busy()
        has_input = bool(self._image or self._text or
                         self.input_stack.currentWidget() is self.text_view)
        self.parse_btn.setEnabled(not busy and has_input)
        self.cancel_btn.setVisible(busy)
        self.setup_btn.setEnabled(not busy)
        rows = self._selected_rows()
        self.duplicate_btn.setEnabled(bool(rows))
        self.delete_btn.setEnabled(bool(rows))
        self.clear_btn.setEnabled(self.model.rowCount() > 0 or has_input)
        blocked = len(self.model.blocked())
        ready = sum(1 for d in self.model.included() if not d.problems())
        self.blocked_label.setText(
            f"⚠ {blocked} ticked {'event needs' if blocked == 1 else 'events need'} fixing "
            "(red rows) or unticking" if blocked else ""
        )
        self.send_btn.setText(f"Send {ready} to Review Queue" if ready else "Send to Review Queue")
        self.send_btn.setEnabled(ready > 0 and not blocked)


class LlmView(QWidget):
    changed = Signal()
    status_message = Signal(str)

    def __init__(self, service: LlmService, repo: Repository) -> None:
        super().__init__()
        self.service = service
        self.setup_page = SetupPage(service)
        self.parse_page = ParsePage(service, repo)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.setup_page)
        self.stack.addWidget(self.parse_page)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stack)

        self.setup_page.done.connect(self.show_parsing)
        self.setup_page.status_message.connect(self.status_message)
        self.parse_page.open_setup.connect(self.show_setup)
        self.parse_page.status_message.connect(self.status_message)
        self.parse_page.changed.connect(self.changed)
        if service.ready:
            self.show_parsing()
        else:
            self.stack.setCurrentWidget(self.setup_page)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self.stack.currentWidget() is self.setup_page:
            self.setup_page.detect_hardware()

    def show_setup(self) -> None:
        self.stack.setCurrentWidget(self.setup_page)
        if self.isVisible():
            self.setup_page.detect_hardware()

    def show_parsing(self) -> None:
        self.parse_page.refresh_model_label()
        self.stack.setCurrentWidget(self.parse_page)

    def is_busy(self) -> bool:
        return self.setup_page.is_busy() or self.parse_page.is_busy()

    def shutdown(self) -> None:
        self.setup_page.cancel_and_wait()
        self.parse_page.cancel_and_wait()
        self.service.shutdown()
