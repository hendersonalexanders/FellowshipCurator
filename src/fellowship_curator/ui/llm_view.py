"""The LLM Parsing tab: open images (one, several, or a whole folder) or paste text, let
the local model read the events, fix anything it got wrong in the preview, then send them
to the Review Queue. Images are read one after another; each one's events appear in the
preview as soon as it's done.

Until a model is downloaded the tab shows Model setup instead; afterwards setup is one
button away.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PySide6.QtCore import (
    QBuffer,
    QDate,
    QIODevice,
    QItemSelectionModel,
    QMimeData,
    QObject,
    QSize,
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
    QIcon,
    QImage,
    QKeySequence,
    QPixmap,
    QResizeEvent,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QDateEdit,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTableView,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from fellowship_curator.llm.drafts import SAME, SIMILAR, DraftEvent, match, to_scraped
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
SOURCE_NAME = "Flyers & Screenshots"  # what the person sees; the id stays the same
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
_FALLBACK_TZ = "America/Chicago"
BATCH_CONFIRM_AT = 10  # parsing more images than this at once asks first


def _qdate(d: date) -> QDate:
    return QDate(d.year, d.month, d.day)


def local_zone() -> ZoneInfo:
    try:
        return ZoneInfo(bytes(QTimeZone.systemTimeZoneId().data()).decode())
    except (ZoneInfoNotFoundError, ValueError, UnicodeDecodeError):
        return ZoneInfo(_FALLBACK_TZ)


def _start_day(event: ScrapedEvent) -> date:
    return event.start.date() if isinstance(event.start, datetime) else event.start


type Existing = list[tuple[str, date | None, str]]  # title, start day, where it is


def existing_events(repo: Repository, preview: Sequence[DraftEvent] = ()) -> Existing:
    """Events a new draft might repeat: the Review Queue, the Accepted list, and other
    rows already in the preview (e.g. from a "part 1" post when reading "part 2")."""
    existing: Existing = []
    existing += [
        (item.version.data.title, _start_day(item.version.data), "already in the Review Queue")
        for item in repo.pending_queue()
    ]
    existing += [(a.data.title, _start_day(a.data), "already in the Accepted list")
                 for a in repo.accepted()]
    existing += [(d.title, d.start_date, f"also read from {d.source_label or 'another image'}")
                 for d in preview]
    return existing


def duplicate_note(draft: DraftEvent, existing: Existing) -> tuple[str, bool]:
    """(what to tell the user, whether it's the same event). A title that only contains
    another ("Farmers Market" / "Uptown Farmers Market") is worth a look, not the same."""
    similar = ""
    for title, day, where in existing:
        kind = match(draft.title, draft.start_date, title, day)
        if kind == SAME:
            return f"Looks like “{title}”, {where}", True
        if kind == SIMILAR and not similar:
            similar = f"Similar to “{title}”, {where}: check it isn't the same event"
    return similar, False


def mark_duplicates(
    drafts: list[DraftEvent], repo: Repository, preview: Sequence[DraftEvent] = ()
) -> None:
    """Flag drafts that look like events the user already has. The same event starts
    unticked; a similar one stays ticked, with a note to check it."""
    existing = existing_events(repo, preview)
    for draft in drafts:
        draft.duplicate_of, same = duplicate_note(draft, existing)
        if same:
            draft.include = False


class InputState(StrEnum):
    PENDING = "Not parsed yet"
    RUNNING = "Parsing…"
    DONE = "Done"
    FAILED = "Failed"


@dataclass(slots=True)
class ParseInput:
    """One thing to parse: an image (from a file or the clipboard) or pasted text."""

    key: str
    name: str
    data: bytes | None = None
    text: str | None = None
    state: InputState = InputState.PENDING
    detail: str = ""  # "12 events", or why it failed

    @property
    def stem(self) -> str:
        return Path(self.name).stem


def image_files(folder: Path) -> list[Path]:
    """The images directly inside `folder`, in name order."""
    try:
        return sorted(
            (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES),
            key=lambda p: p.name.casefold(),
        )
    except OSError:
        return []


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
            "<p style='margin-top:40px'>Drop images of event lists (or a folder of them) "
            "here,<br>paste one with <b>Ctrl+V</b>, or click <b>Open…</b></p>"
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
        self._inputs: list[ParseInput] = []
        self._seen: dict[str, ParseInput] = {}  # every input this session, to show row origins
        self._items: dict[str, QListWidgetItem] = {}
        self._next_key = 0
        self._task: BackgroundTask | None = None
        self._batch: list[ParseInput] = []
        self._batch_size = 0
        self._batch_found = 0
        self._batch_done = 0
        self._batch_failed: list[ParseInput] = []
        self._batch_warnings: list[str] = []
        self._stopping = False
        self._started = 0.0
        self._progress_text = ""
        self.setAcceptDrops(True)

        # -- input bar
        self.open_btn = QToolButton()
        self.open_btn.setText("Open…")
        self.open_btn.setToolTip("Open one or more images (Ctrl+O), or a whole folder of them")
        self.open_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.open_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.open_btn.setMinimumHeight(28)
        open_menu = QMenu(self.open_btn)
        self.open_images_action = open_menu.addAction("Images…", self._browse_images)
        self.open_images_action.setShortcut(QKeySequence.StandardKey.Open)
        self.open_folder_action = open_menu.addAction("Folder of images…", self._browse_folder)
        self.open_btn.setMenu(open_menu)
        self.open_btn.clicked.connect(self._browse_images)
        self.addAction(self.open_images_action)  # Ctrl+O works anywhere on the page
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
        self.source_edit.setToolTip(
            "Optional. Noted in each event's details. With several images, each event also "
            "notes which image it came from."
        )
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

        # -- left: what's being parsed (a list when there are several, and the viewer)
        self.input_list = QListWidget()
        self.input_list.setIconSize(QSize(48, 48))
        self.input_list.setUniformItemSizes(True)
        self.input_list.currentItemChanged.connect(self._list_selection_changed)
        self.input_list.hide()
        self.image_pane = _ImagePane()
        self.text_view = QPlainTextEdit()
        self.text_view.setPlaceholderText("Pasted text to parse")
        self.input_stack = QStackedWidget()
        self.input_stack.addWidget(self.image_pane)
        self.input_stack.addWidget(self.text_view)
        left = QSplitter(Qt.Orientation.Vertical)
        left.addWidget(self.input_list)
        left.addWidget(self.input_stack)
        left.setStretchFactor(1, 1)
        left.setSizes([220, 700])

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
        self.model.identity_edited.connect(self._recheck_duplicate)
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

        hint = QLabel("Check each row against the image (selecting a row shows the image it "
                      "came from). Double-click a cell to fix it; untick events you don't "
                      "want. Red rows need fixing before sending.")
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
        splitter.addWidget(left)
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

    @property
    def inputs(self) -> list[ParseInput]:
        return list(self._inputs)

    def _new_input(self, name: str, data: bytes | None = None,
                   text: str | None = None) -> ParseInput:
        self._next_key += 1
        item = ParseInput(f"input-{self._next_key}", name, data, text)
        self._seen[item.key] = item
        return item

    def _set_inputs(self, inputs: list[ParseInput], source: str | None) -> None:
        """Replace what's loaded (the preview keeps any rows already read)."""
        self._inputs = inputs
        self._items.clear()
        self.input_list.blockSignals(True)
        self.input_list.clear()
        for item in inputs:
            row = QListWidgetItem()
            if item.data is not None:
                image = QImage.fromData(item.data)
                row.setIcon(QIcon(QPixmap.fromImage(image.scaled(
                    48, 48, Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation))))
            row.setData(Qt.ItemDataRole.UserRole, item.key)
            self.input_list.addItem(row)
            self._items[item.key] = row
            self._refresh_item(item)
        self.input_list.blockSignals(False)
        self.input_list.setVisible(len(inputs) > 1)
        if source is not None:
            self.source_edit.setText(source)
        if inputs:
            self._show_input(inputs[0])
        self._update_buttons()

    def _refresh_item(self, item: ParseInput) -> None:
        if row := self._items.get(item.key):
            status = item.state.value if not item.detail else (
                item.detail if item.state is InputState.DONE else f"Failed: {item.detail}")
            row.setText(f"{item.name}\n{status}")
            row.setToolTip(f"{item.name}: {status}")

    def _show_input(self, item: ParseInput) -> None:
        if item.text is not None:
            self.text_view.setPlainText(item.text)
            self.input_stack.setCurrentWidget(self.text_view)
        elif item.data is not None:
            self.image_pane.show_image(QImage.fromData(item.data))
            self.input_stack.setCurrentWidget(self.image_pane)
        if (row := self._items.get(item.key)) and self.input_list.currentItem() is not row:
            self.input_list.blockSignals(True)
            self.input_list.setCurrentItem(row)
            self.input_list.blockSignals(False)

    def _list_selection_changed(self, current: QListWidgetItem | None) -> None:
        if current is not None:
            key = current.data(Qt.ItemDataRole.UserRole)
            if key in self._seen:
                self._show_input(self._seen[key])

    def load_image_bytes(self, data: bytes, name: str = "") -> bool:
        if QImage.fromData(data).isNull():
            self.status_message.emit(f"Couldn't read {name or 'that'} as an image.")
            return False
        self._set_inputs([self._new_input(name or "Pasted image", data)],
                         Path(name).stem if name else "")
        return True

    def load_text(self, text: str) -> None:
        self._set_inputs([self._new_input("Pasted text", text=text)], None)

    def load_file(self, path: Path) -> bool:
        return self.load_files([path])

    def load_files(self, paths: list[Path], source: str | None = None) -> bool:
        """Load images to parse; unreadable files are skipped (and reported)."""
        loaded, skipped = [], []
        for path in paths:
            try:
                data = path.read_bytes()
            except OSError:
                skipped.append(path.name)
                continue
            if QImage.fromData(data).isNull():
                skipped.append(path.name)
                continue
            loaded.append(self._new_input(path.name, data))
        if skipped:
            self.status_message.emit(f"Skipped {len(skipped)} file(s) that aren't readable "
                                     f"images: {', '.join(skipped[:5])}")
        if not loaded:
            return False
        if source is None:
            source = loaded[0].stem if len(loaded) == 1 else paths[0].parent.name
        self._set_inputs(loaded, source)
        if len(loaded) > 1:
            self.progress_label.setText(f"{len(loaded)} images loaded. Press Parse to read "
                                        "them all.")
        return True

    def load_folder(self, folder: Path) -> bool:
        files = image_files(folder)
        if not files:
            self.status_message.emit(f"No images found in {folder.name or folder}.")
            return False
        return self.load_files(files, source=folder.name)

    def _browse_images(self) -> None:
        patterns = " ".join(f"*{s}" for s in sorted(IMAGE_SUFFIXES))
        names, _ = QFileDialog.getOpenFileNames(
            self, "Open images", "", f"Images ({patterns})")
        if names:
            self.load_files([Path(n) for n in names])

    def _browse_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Open a folder of images")
        if folder:
            self.load_folder(Path(folder))

    def _paste_shortcut(self) -> None:
        """Ctrl+V loads the clipboard as something to parse, unless the cursor is in a
        box you type into (a cell being edited, the source, a date): then it pastes there."""
        focus: QObject | None = QGuiApplication.focusObject()
        if isinstance(focus, QAbstractSpinBox):  # date and time boxes
            focus = focus.findChild(QLineEdit)
        elif isinstance(focus, QComboBox) and focus.isEditable():
            focus = focus.lineEdit()
        if isinstance(focus, (QLineEdit, QPlainTextEdit)) and focus is not self.text_view:
            focus.paste()
            return
        self.paste()

    def paste(self) -> None:
        clipboard = QGuiApplication.clipboard()
        self.load_mime(clipboard.mimeData())

    def load_mime(self, mime: QMimeData | None) -> bool:
        if mime is None:
            return False
        paths = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()]
        folders = [p for p in paths if p.is_dir()]
        files = [p for p in paths if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
        for folder in folders:
            files += image_files(folder)
        if files:
            source = folders[0].name if len(folders) == 1 and len(paths) == 1 else None
            return self.load_files(files, source)
        if mime.hasImage():
            image = QImage(mime.imageData())
            if not image.isNull():
                buffer = QBuffer()
                buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                image.save(buffer, "PNG")  # type: ignore[call-overload]  # stub says bytes; runtime wants str
                return self.load_image_bytes(bytes(buffer.data().data()))
        if mime.hasText() and mime.text().strip() and not paths:
            self.load_text(mime.text())
            return True
        self.status_message.emit("Nothing to use: copy or drop images, a folder, or text.")
        return False

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime.hasImage() or any(
            Path(u.toLocalFile()).is_dir()
            or Path(u.toLocalFile()).suffix.lower() in IMAGE_SUFFIXES
            for u in mime.urls()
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
            for item in self._inputs:  # parse the text as edited
                if item.text is not None:
                    item.text = self.text_view.toPlainText()
        todo = [i for i in self._inputs if i.state is not InputState.DONE]
        todo = todo or list(self._inputs)  # everything parsed already: read it all again
        todo = [i for i in todo if i.data is not None or (i.text and i.text.strip())]
        if not todo:
            self.status_message.emit("Open, paste or drop an image first.")
            return
        if reason := self._service.unavailable_reason():
            QMessageBox.information(self, SOURCE_NAME, reason)
            return
        if len(todo) > BATCH_CONFIRM_AT and not self._confirm_batch(len(todo)):
            return
        for item in todo:
            item.state, item.detail = InputState.PENDING, ""
            self._refresh_item(item)
        self._batch, self._batch_size = todo, len(todo)
        self._batch_found, self._batch_done, self._batch_failed = 0, 0, []
        self._batch_warnings = []
        self._stopping = False
        self._started = time.monotonic()
        self._timer.start()
        self._parse_next()

    def _confirm_batch(self, count: int) -> bool:
        per_image = self._service.settings().estimate(30)
        estimate = (f" On this computer that's roughly {count * per_image / 60:.0f} minutes "
                    "for long lists, less for small flyers." if per_image else "")
        return QMessageBox.question(
            self, "Parse images",
            f"Parse {count} images?{estimate} Events appear in the preview as each image "
            "finishes, and you can cancel at any time.",
        ) == QMessageBox.StandardButton.Yes

    def _label_for(self, item: ParseInput) -> str:
        base = self.source_edit.text().strip()
        if len(self._inputs) <= 1:
            return base
        return f"{base} – {item.stem}" if base else item.stem

    def _parse_next(self) -> None:
        if self._stopping or not self._batch:
            self._batch_finished()
            return
        item = self._batch.pop(0)
        item.state = InputState.RUNNING
        self._refresh_item(item)
        self._show_input(item)
        number = self._batch_size - len(self._batch)
        prefix = f"Image {number} of {self._batch_size} ({item.name}): " \
            if self._batch_size > 1 else ""
        service, reference, label = self._service, self.reference_date, self._label_for(item)
        data, text = item.data, item.text

        def work(
            cancel: threading.Event, progress: Callable[[str], None]
        ) -> tuple[list[DraftEvent], list[str]]:
            warnings: list[str] = []

            def report(message: str) -> None:
                progress(prefix + message)

            if data is not None:
                drafts = service.extract_image(data, reference, cancel, report, warnings.append)
            else:
                drafts = service.extract_text(text or "", reference, cancel, report,
                                              warnings.append)
            for draft in drafts:
                draft.source_label = label
                draft.origin = item.key
            return drafts, warnings

        task = BackgroundTask(work, f"LLM parse of {item.name}")
        task.deliver_to(
            self,
            succeeded=lambda drafts: self._parsed_one(item, drafts),
            progress=self._on_progress,
            failed=lambda error: self._failed_one(item, error),
            cancelled=lambda: self._cancelled_one(item),
            done=self._task_done,
        )
        self._task = task
        self._on_progress(prefix + "Starting…")
        self._update_buttons()
        QThreadPool.globalInstance().start(task)

    def _on_progress(self, message: str) -> None:
        self._progress_text = message
        self._tick()

    def _tick(self) -> None:
        elapsed = int(time.monotonic() - self._started)
        self.progress_label.setText(f"{self._progress_text}  ({elapsed // 60}:{elapsed % 60:02d})")

    def _parsed_one(self, item: ParseInput, result: object) -> None:
        assert isinstance(result, tuple)
        drafts, warnings = result
        mark_duplicates(drafts, self._repo, self.model.drafts)
        first_new = self.model.rowCount()
        self.model.append(drafts)
        item.state, item.detail = InputState.DONE, f"{len(drafts)} events"
        if warnings:
            item.detail += " (may be incomplete)"
            self._batch_warnings += [f"{item.name}: {w}" for w in warnings]
        self._refresh_item(item)
        self._batch_found += len(drafts)
        self._batch_done += 1
        if drafts and first_new == 0:
            self.table.selectRow(0)

    def _failed_one(self, item: ParseInput, error: str) -> None:
        item.state, item.detail = InputState.FAILED, error
        self._refresh_item(item)
        self._batch_failed.append(item)

    def _cancelled_one(self, item: ParseInput) -> None:
        item.state, item.detail = InputState.PENDING, ""
        self._refresh_item(item)
        self._stopping = True

    def _task_done(self) -> None:
        self._task = None
        self._parse_next()

    def _batch_finished(self) -> None:
        self._timer.stop()
        seconds = time.monotonic() - self._started
        done = self._batch_done
        drafts = self.model.drafts
        dupes = sum(1 for d in drafts if d.duplicate_of and not d.include)
        similar = sum(1 for d in drafts if d.duplicate_of and d.include)
        flagged = sum(1 for d in drafts if d.include and d.problems())
        notes = []
        if self._batch_warnings:
            notes.append(f"{len(self._batch_warnings)} list(s) may be incomplete")
        if dupes:
            notes.append(f"{dupes} look like events you already have (unticked)")
        if similar:
            notes.append(f"{similar} are similar to ones you have (check them)")
        if flagged:
            notes.append(f"{flagged} need fixing")
        extra = f"; {', '.join(notes)}" if notes else ""
        what = f"{done} of {self._batch_size} images" if self._batch_size > 1 else "the image"
        took = f"{seconds / 60:.0f} min" if seconds >= 90 else f"{seconds:.0f} s"
        if self._stopping:
            message = f"Cancelled. Read {what}: {self._batch_found} events{extra}."
        elif done == 0 and self._batch_failed:
            message = "Parsing failed."
        elif self._batch_size > 1:
            message = f"Read {what}: found {self._batch_found} events in {took}{extra}."
        else:
            message = f"Found {self._batch_found} events in {took}{extra}."
        self.progress_label.setText(message)
        self._batch = []
        self._update_buttons()
        if self._batch_warnings:
            QMessageBox.warning(self, "Some events may be missing",
                                "\n\n".join(self._batch_warnings[:10]))
        if self._batch_failed:
            lines = "\n".join(f"• {i.name}: {i.detail}" for i in self._batch_failed[:10])
            QMessageBox.warning(
                self, "Parsing failed",
                lines if self._batch_size == 1 else
                f"{len(self._batch_failed)} of {self._batch_size} images couldn't be read:\n\n"
                f"{lines}\n\nPress Parse to try them again.",
            )

    def _cancel(self) -> None:
        if self._task:
            self._stopping = True
            self._task.cancel()
            self._progress_text = "Cancelling…"
            self._tick()

    def is_busy(self) -> bool:
        return self._task is not None

    def cancel_and_wait(self) -> None:
        self._stopping = True
        self._batch = []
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
        if draft and draft.origin in self._seen and not self.is_busy():
            self._show_input(self._seen[draft.origin])  # the image this row was read from
        self._update_buttons()

    def _edit_selected(self, field: str, value: str) -> None:
        rows = self._selected_rows()
        if len(rows) == 1:
            setattr(self.model.draft(rows[0]), field, value)

    def _add_row(self) -> None:
        rows = self._selected_rows()
        row = rows[-1] + 1 if rows else self.model.rowCount()
        near = self.model.draft(rows[-1]) if rows else None
        self.model.insert(row, DraftEvent(
            start_date=near.start_date if near else self.reference_date,
            source_label=near.source_label if near else self.source_edit.text(),
            origin=near.origin if near else "",
        ))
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

    def _recheck_duplicate(self, row: int) -> None:
        """After a title or date is fixed by hand, check it against what's already there
        again (the tick is left as the user set it)."""
        draft = self.model.draft(row)
        others = [d for d in self.model.drafts if d is not draft]
        draft.duplicate_of, _ = duplicate_note(draft, existing_events(self._repo, others))
        self.model.row_changed(row)

    def _delete_rows(self) -> None:
        self.model.remove_rows(self._selected_rows())

    def _clear(self) -> None:
        if self.model.rowCount() and QMessageBox.question(
            self, "Clear", f"Remove all {self.model.rowCount()} rows from the preview?"
        ) != QMessageBox.StandardButton.Yes:
            return
        self.model.set_drafts([])
        self._seen.clear()
        self._set_inputs([], None)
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
        has_input = bool(self._inputs)
        self.parse_btn.setEnabled(not busy and has_input)
        todo = sum(1 for i in self._inputs if i.state is not InputState.DONE)
        count = todo or len(self._inputs)
        self.parse_btn.setText(f"Parse {count} images" if count > 1 else "Parse")
        self.cancel_btn.setVisible(busy)
        self.setup_btn.setEnabled(not busy)
        self.open_btn.setEnabled(not busy)
        self.open_images_action.setEnabled(not busy)
        self.paste_btn.setEnabled(not busy)
        rows = self._selected_rows()
        self.duplicate_btn.setEnabled(bool(rows))
        self.delete_btn.setEnabled(bool(rows))
        self.clear_btn.setEnabled(not busy and (self.model.rowCount() > 0 or has_input))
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
