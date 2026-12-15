"""Model setup: shows this computer's hardware, recommends a model, downloads it, and
runs a quick speed check to pick the fastest place to run it (graphics card or processor).

Layout: a centered area that follows the window. On the left, the hardware and a status
panel (download → speed check → ready, with progress); on the right, one card per model
with its accuracy, expected speed on this computer, and status badges.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from enum import StrEnum

from PySide6.QtCore import Qt, QThreadPool, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QBoxLayout,
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from fellowship_curator.llm import download, hardware, speedcheck
from fellowship_curator.llm.catalog import (
    BY_ID,
    MODELS,
    ModelSpec,
    fits,
    needs,
    recommend,
    rough_estimate,
)
from fellowship_curator.llm.hardware import Hardware
from fellowship_curator.llm.service import LlmService
from fellowship_curator.llm.settings import CPU, LlmSettings
from fellowship_curator.ui.workers import BackgroundTask

GB = 1_000_000_000
LIST_EVENTS = 30  # time estimates are quoted for a long list of this many events


def _gb(n: int) -> str:
    return f"{n / GB:.1f} GB"


def _mem(n: int) -> str:
    """Memory the way Windows shows it (a "16 GB" stick is 16 GiB)."""
    return f"{n / 1024**3:.0f} GB"


def _duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} seconds"
    return f"{seconds / 60:.0f} minutes"


def _span(low: float, high: float) -> str:
    if high < 90:
        return f"{low:.0f}–{high:.0f} seconds"
    if low < 90:
        return f"{low:.0f} seconds to {high / 60:.0f} minutes"
    return f"{low / 60:.0f}–{high / 60:.0f} minutes"


# Badge colors (tint + border) that read on both light and dark themes.
_BADGES = {
    "recommended": "210, 153, 34",
    "downloaded": "63, 185, 80",
    "in-use": "56, 139, 253",
    "partial": "139, 148, 158",
}
_CARD_QSS = """
#modelCard { border: 1px solid palette(mid); border-radius: 6px; }
#modelCard[selected="true"] { border: 2px solid palette(highlight); }
"""
_BAR_QSS = """
QProgressBar { border: none; border-radius: 3px; background: palette(mid); }
QProgressBar::chunk { border-radius: 3px; background: rgb(%s); }
"""
_MUTED = "color: palette(placeholder-text);"
# The way out of setup once a model is ready: big, in the accent color.
_START_QSS = """
QPushButton {
    background: palette(highlight); color: palette(highlighted-text);
    border: none; border-radius: 6px; padding: 12px 20px;
    font-size: 15px; font-weight: bold;
}
QPushButton:hover { background: palette(highlight); border: 2px solid palette(light); }
QPushButton:pressed { padding-top: 13px; padding-bottom: 11px; }
QPushButton:disabled { background: palette(mid); color: palette(placeholder-text); }
"""

# Content width follows the window: this share of it, within these bounds.
_WIDTH_SHARE = 0.85
_MIN_WIDTH, _MAX_WIDTH = 720, 1400
_SIDE_BY_SIDE_AT = 1000  # content at least this wide puts the two columns side by side


def _badge(kind: str, text: str) -> QLabel:
    label = QLabel(text)
    rgb = _BADGES[kind]
    label.setStyleSheet(
        f"QLabel {{ background: rgba({rgb}, 0.18); border: 1px solid rgba({rgb}, 0.8);"
        " border-radius: 9px; padding: 1px 8px; }"
    )
    return label


def _bar(percent: int) -> QProgressBar:
    bar = QProgressBar()
    bar.setRange(0, 100)
    bar.setValue(percent)
    bar.setTextVisible(False)
    bar.setFixedHeight(7)
    color = "63, 185, 80" if percent >= 95 else "210, 153, 34" if percent >= 85 \
        else "218, 54, 51"
    bar.setStyleSheet(_BAR_QSS % color)
    return bar


class _ModelCard(QFrame):
    """One model choice: name, tier and size, status badges, description, accuracy bars,
    and what to expect on this computer. Clicking anywhere on the card selects it."""

    def __init__(self, spec: ModelSpec) -> None:
        super().__init__()
        self.spec = spec
        self.setObjectName("modelCard")
        self.setStyleSheet(_CARD_QSS)
        self.radio = QRadioButton(spec.display_name)
        font = self.radio.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() * 1.1)
        self.radio.setFont(font)
        self.radio.toggled.connect(self._selected_changed)
        self.tier_label = QLabel(f"{spec.tier}  ·  {_gb(spec.download_size)} download")
        self.tier_label.setStyleSheet(_MUTED)
        self.badges = QHBoxLayout()
        self.badges.setSpacing(6)
        top = QHBoxLayout()
        top.addWidget(self.radio)
        top.addSpacing(12)
        top.addWidget(self.tier_label)
        top.addStretch(1)
        top.addLayout(self.badges)

        self.blurb = QLabel(spec.blurb)
        self.blurb.setWordWrap(True)

        scores = QGridLayout()
        scores.setHorizontalSpacing(10)
        scores.setVerticalSpacing(3)
        for row, (name, percent) in enumerate(
            (("Events found", spec.found_pct), ("Dates right", spec.dates_pct))
        ):
            label = QLabel(name)
            label.setStyleSheet(_MUTED)
            scores.addWidget(label, row, 0)
            scores.addWidget(_bar(percent), row, 1)
            scores.addWidget(QLabel(f"{percent}%"), row, 2)
        scores.setColumnStretch(1, 1)
        scores.setColumnMinimumWidth(2, 36)
        scores_box = QWidget()
        scores_box.setLayout(scores)
        scores_box.setToolTip("From testing on 179 events across 7 real event-list images")
        scores_box.setMaximumWidth(460)

        self.expect_label = QLabel()
        self.expect_label.setWordWrap(True)
        self.expect_label.setStyleSheet(_MUTED)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        self.warning.setStyleSheet("color: rgb(210, 153, 34);")
        self.warning.hide()

        body = QVBoxLayout()
        body.setContentsMargins(26, 0, 0, 0)  # line up under the name, past the bubble
        body.setSpacing(6)
        for widget in (self.blurb, scores_box, self.expect_label, self.warning):
            body.addWidget(widget)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(6)
        layout.addLayout(top)
        layout.addLayout(body)

    def set_status(
        self, badges: list[tuple[str, str]], expect: str, warning: str | None
    ) -> None:
        while self.badges.count():
            item = self.badges.takeAt(0)
            if item is not None and (widget := item.widget()):
                widget.deleteLater()
        for kind, text in badges:
            self.badges.addWidget(_badge(kind, text))
        self.expect_label.setText(expect)
        self.warning.setText(f"⚠ {warning}" if warning else "")
        self.warning.setVisible(bool(warning))

    def badge_texts(self) -> list[str]:
        items = (self.badges.itemAt(i) for i in range(self.badges.count()))
        return [w.text() for item in items
                if item is not None and isinstance(w := item.widget(), QLabel)]

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self.isEnabled():
            self.radio.setChecked(True)
        super().mousePressEvent(event)

    def _selected_changed(self, checked: bool) -> None:
        self.setProperty("selected", checked)
        self.style().unpolish(self)
        self.style().polish(self)


class _AutoLabel(QLabel):
    """A wrapping label that takes no space while it has nothing to say."""

    def __init__(self) -> None:
        super().__init__()
        self.setWordWrap(True)
        self.hide()

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setVisible(bool(text))

    def clear(self) -> None:
        self.setText("")


class Step(StrEnum):
    PENDING = "○"
    ACTIVE = "●"
    DONE = "✓"
    FAILED = "✕"


class _StepRow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.icon = QLabel()
        self.icon.setFixedWidth(22)
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.text = QLabel()
        self.text.setWordWrap(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self.text, 1)

    def set(self, state: Step, text: str) -> None:
        self.state = state
        colors = {Step.DONE: "rgb(63, 185, 80)", Step.ACTIVE: "palette(highlight)",
                  Step.FAILED: "rgb(218, 54, 51)", Step.PENDING: "palette(placeholder-text)"}
        self.icon.setText(state.value)
        self.icon.setStyleSheet(f"color: {colors[state]}; font-weight: bold;")
        self.text.setText(text)
        self.text.setStyleSheet("" if state is not Step.PENDING else _MUTED)


class _Task(StrEnum):
    HARDWARE = "hardware"
    DOWNLOAD = "download"
    SPEED = "speed"


class SetupPage(QWidget):
    done = Signal()  # a model is ready; go to parsing
    status_message = Signal(str)

    def __init__(self, service: LlmService) -> None:
        super().__init__()
        self._service = service
        self._hw: Hardware | None = None
        self._task: BackgroundTask | None = None
        self._task_kind: _Task | None = None
        self._failed: _Task | None = None
        self._recommended: ModelSpec | None = None
        self._radios: dict[str, QRadioButton] = {}
        self.cards: dict[str, _ModelCard] = {}

        title = QLabel("<h2>Set up image reading</h2>")
        intro = QLabel(
            "This tab reads event lists from flyers and screenshots using an AI model that "
            "runs entirely on this computer: free, private, and offline once downloaded. "
            "Pick a model; it downloads once and is kept for later."
        )
        intro.setWordWrap(True)

        # -- left column: hardware, then status
        self.hardware_box = QGroupBox("This computer")
        self.hardware_form = QFormLayout(self.hardware_box)
        self.hardware_form.addRow(QLabel("Checking hardware…"))

        self.status_box = QGroupBox("Status")
        self.steps = {kind: _StepRow() for kind in ("download", "speed", "ready")}
        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.progress.hide()
        self.progress_label = _AutoLabel()
        self.result_label = _AutoLabel()
        self.result_label.setTextFormat(Qt.TextFormat.RichText)
        self.back_btn = QPushButton("Start parsing  →")
        self.back_btn.setStyleSheet(_START_QSS)
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.setMinimumHeight(52)
        self.back_btn.clicked.connect(self.done.emit)
        self.start_caption = QLabel()
        self.start_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.start_caption.setStyleSheet(_MUTED)
        status = QVBoxLayout(self.status_box)
        for step_row in self.steps.values():
            status.addWidget(step_row)
        status.addSpacing(6)
        status.addWidget(self.progress)
        status.addWidget(self.progress_label)
        status.addWidget(self.result_label)
        status.addSpacing(10)
        status.addWidget(self._section("Storage"))
        self.storage_label = QLabel()
        self.storage_label.setWordWrap(True)
        self.storage_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        open_folder = QPushButton("Open folder")
        open_folder.clicked.connect(lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(self._service.models_root))))
        storage = QHBoxLayout()
        storage.addWidget(self.storage_label, 1)
        storage.addWidget(open_folder, 0, Qt.AlignmentFlag.AlignTop)
        status.addLayout(storage)
        status.addSpacing(10)
        status.addWidget(self._section("Tips for good results"))
        tips = QLabel(
            "• Set <i>Dates relative to</i> to the day the post or flyer was published: "
            "listings rarely give the year.<br>"
            "• Full-page screenshots are fine; tall ones are read in overlapping parts.<br>"
            "• Always skim the preview against the image before sending. Red rows must be "
            "fixed; amber rows are worth a second look."
        )
        tips.setWordWrap(True)
        tips.setTextFormat(Qt.TextFormat.RichText)
        status.addWidget(tips)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)
        left_layout.addWidget(self.hardware_box)
        left_layout.addWidget(self.status_box)
        left_layout.addSpacing(4)
        left_layout.addWidget(self.back_btn)
        left_layout.addWidget(self.start_caption)
        left_layout.addStretch(1)

        # -- right column: models
        self.models_box = QGroupBox("Model")
        self.models_layout = QVBoxLayout(self.models_box)
        self.models_layout.setSpacing(8)
        self.model_group = QButtonGroup(self)
        self.model_group.idToggled.connect(lambda *_: self._update_buttons())
        self.recommend_label = QLabel()
        self.recommend_label.setWordWrap(True)
        self.models_layout.addWidget(self.recommend_label)
        for spec in reversed(MODELS):  # most capable first
            card = _ModelCard(spec)
            self.cards[spec.id] = card
            self._radios[spec.id] = card.radio
            self.model_group.addButton(card.radio, MODELS.index(spec))
            self.models_layout.addWidget(card)

        self.device_combo = QComboBox()
        self.device_combo.activated.connect(self._device_chosen)
        device_row = QHBoxLayout()
        device_row.addWidget(QLabel("Run on:"))
        device_row.addWidget(self.device_combo, 1)
        self.models_layout.addLayout(device_row)

        self.action_btn = QPushButton("Download and set up")
        self.action_btn.setDefault(True)
        self.action_btn.clicked.connect(self._start_selected)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self._cancel)
        self.speed_btn = QPushButton("Run speed check")
        self.speed_btn.clicked.connect(self._run_speed_check)
        self.delete_btn = QPushButton("Delete download")
        self.delete_btn.clicked.connect(self._delete_selected)
        buttons = QHBoxLayout()
        for button in (self.action_btn, self.cancel_btn, self.speed_btn):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.delete_btn)
        self.models_layout.addLayout(buttons)

        # Side by side when there's room (models wider), stacked otherwise.
        self.columns = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.columns.setSpacing(16)
        self.columns.addWidget(left, 2, Qt.AlignmentFlag.AlignTop)
        self.columns.addWidget(self.models_box, 3, Qt.AlignmentFlag.AlignTop)

        # A centered area whose size follows the window.
        self.content = QWidget()
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(title)
        layout.addWidget(intro)
        layout.addSpacing(6)
        layout.addLayout(self.columns)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.content)
        row.addStretch(1)
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(24, 16, 24, 16)
        page_layout.addStretch(1)  # a little above center when the window is taller
        page_layout.addLayout(row)
        page_layout.addStretch(2)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        self._fit_width(self.width())

        self._refresh_models()
        self._update_buttons()

    @staticmethod
    def _section(text: str) -> QLabel:
        label = QLabel(f"<b>{text}</b>")
        return label

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_width(event.size().width())

    def _fit_width(self, window_width: int) -> None:
        width = int(min(max(window_width * _WIDTH_SHARE, _MIN_WIDTH), _MAX_WIDTH))
        width = min(width, max(window_width - 48, 320))  # never wider than the window
        self.content.setFixedWidth(width)
        side_by_side = width >= _SIDE_BY_SIDE_AT
        self.columns.setDirection(QBoxLayout.Direction.LeftToRight if side_by_side
                                  else QBoxLayout.Direction.TopToBottom)

    # ---- hardware -----------------------------------------------------------------------

    def detect_hardware(self) -> None:
        """Look at the hardware in the background (asking the engine about graphics cards
        takes a second or two)."""
        if self._hw is not None or self.is_busy():
            return
        engine = self._service.engine
        root = self._service.models_root

        def work(cancel: threading.Event, progress: Callable[[str], None]) -> Hardware:
            return hardware.detect(engine.exe if engine else None, root)

        self._start_task(_Task.HARDWARE, BackgroundTask(work, "hardware check"),
                         self._hardware_ready, show_progress=False)

    def set_hardware(self, hw: Hardware) -> None:
        self._hardware_ready(hw)

    def _hardware_ready(self, hw: object) -> None:
        assert isinstance(hw, Hardware)
        self._hw = hw
        while self.hardware_form.rowCount():
            self.hardware_form.removeRow(0)
        self.hardware_form.addRow("Processor:", QLabel(f"{hw.cpu_name} ({hw.cpu_threads} threads)"))
        self.hardware_form.addRow("Memory:", QLabel(_mem(hw.ram)))
        if hw.gpus:
            for gpu in hw.gpus:
                kind = "built-in graphics, shares system memory" if gpu.integrated \
                    else f"graphics card, {_mem(gpu.memory)} video memory"
                label = QLabel(f"{gpu.name} ({kind})")
                label.setWordWrap(True)
                self.hardware_form.addRow("Graphics:", label)
        else:
            self.hardware_form.addRow("Graphics:", QLabel("None usable found"))
        self.hardware_form.addRow("Free disk space:", QLabel(_gb(hw.free_disk)))

        rec = recommend(hw)
        self._recommended = rec.model
        self.recommend_label.setText(f"<b>Recommended: {rec.model.display_name}.</b> {rec.reason}")
        self._fill_devices(hw)
        current = self._service.settings().model
        self._radios[(current or rec.model).id].setChecked(True)
        self._refresh_models()
        self._update_buttons()

    def _fill_devices(self, hw: Hardware) -> None:
        self.device_combo.clear()
        for gpu in sorted(hw.gpus, key=lambda g: g.integrated):
            label = f"{gpu.name} ({'built-in' if gpu.integrated else 'graphics card'})"
            self.device_combo.addItem(label, gpu.device)
        self.device_combo.addItem(f"Processor only ({hw.cpu_name})", CPU)
        saved = self._service.settings()
        index = self.device_combo.findData(saved.device) if saved.model_id else -1
        if index < 0:
            choices = speedcheck.candidate_devices(hw)
            index = self.device_combo.findData(choices[0][0])
        self.device_combo.setCurrentIndex(max(index, 0))

    def _device_name(self, device: str) -> str:
        """The device's own name as the engine reports it, which is how it's found again
        if its id ("Vulkan0") changes; the processor's name for CPU."""
        hw = self._hw
        if hw is None:
            return ""
        if device == CPU:
            return hw.cpu_name
        return next((g.name for g in hw.gpus if g.device == device), "")

    def _device_chosen(self) -> None:
        settings = self._service.settings()
        if settings.model_id:
            settings.device = self.device_combo.currentData()
            settings.device_name = self._device_name(settings.device)
            settings.seconds_per_event = settings.image_seconds = None  # measure again
            self._service.save_settings(settings)
            self.status_message.emit(f"Image reading will run on {settings.device_name}.")
            self._refresh_models()
            self._update_buttons()

    # ---- models and status --------------------------------------------------------------

    def selected_model(self) -> ModelSpec:
        checked = self.model_group.checkedId()
        return MODELS[checked] if checked >= 0 else (self._recommended or BY_ID["qwen3vl-4b"])

    def _refresh_models(self) -> None:
        settings = self._service.settings()
        root = self._service.models_root
        for spec in MODELS:
            badges = []
            if spec is self._recommended:
                badges.append(("recommended", "★ Recommended"))
            if download.is_downloaded(root, spec):
                badges.append(("in-use", "In use") if spec.id == settings.model_id
                              else ("downloaded", "✓ Downloaded"))
            elif (have := download.partial_bytes(root, spec)) > 0:
                badges.append(("partial", f"{have / spec.download_size:.0%} downloaded"))
            self.cards[spec.id].set_status(
                badges, self._expectation(spec, settings), fits(spec, self._hw) if self._hw
                else None,
            )
        self._refresh_status()

    def _expectation(self, spec: ModelSpec, settings: LlmSettings) -> str:
        measured = settings.estimate(LIST_EVENTS) if spec.id == settings.model_id else None
        if measured is not None:
            where = settings.device_name or "this computer"
            speed = f"Measured: about {_duration(measured)} for a {LIST_EVENTS}-event list " \
                    f"on {where}."
        elif self._hw is not None:
            low, high = rough_estimate(spec, self._hw)
            speed = f"About {_span(low, high)} for a {LIST_EVENTS}-event list on this computer."
        else:
            speed = ""
        return f"{speed}  {needs(spec)}.".strip()

    def _refresh_status(self) -> None:
        settings = self._service.settings()
        spec = settings.model
        downloaded = spec is not None and download.is_downloaded(self._service.models_root, spec)
        selected = self.selected_model()
        kind = self._task_kind
        where = settings.device_name or "this computer"

        step = self.steps["download"]
        if kind is _Task.DOWNLOAD:
            step.set(Step.ACTIVE, f"Downloading {selected.display_name}…")
        elif self._failed is _Task.DOWNLOAD:
            step.set(Step.FAILED, "The download didn't finish. Try again; it resumes.")
        elif downloaded and spec:
            step.set(Step.DONE, f"{spec.display_name} downloaded and verified")
        else:
            step.set(Step.PENDING, "Download a model")

        step = self.steps["speed"]
        if kind is _Task.SPEED:
            step.set(Step.ACTIVE, "Speed check: reading a small test flyer…")
        elif self._failed is _Task.SPEED:
            step.set(Step.FAILED, "The speed check failed (details below)")
        elif downloaded and settings.seconds_per_event is not None:
            step.set(Step.DONE, f"Speed check passed on {where}")
        else:
            step.set(Step.PENDING, "Speed check: picks the graphics card or processor")

        step = self.steps["ready"]
        estimate = settings.estimate(LIST_EVENTS)
        if self._service.ready and spec:
            timing = (f" About {_duration(estimate)} for a {LIST_EVENTS}-event list."
                      if estimate is not None else "")
            step.set(Step.DONE, f"<b>Ready:</b> {spec.display_name} on {where}.{timing}")
        else:
            step.set(Step.PENDING, "Ready to parse")
        if self._service.ready and spec:
            self.start_caption.setText(f"Using {spec.display_name} on {where}")
        used = sum(download.partial_bytes(self._service.models_root, m) for m in MODELS)
        self.storage_label.setText(
            f"Models are kept in {self._service.models_root} ({_gb(used)} used), "
            "outside the app, so updates and reinstalls don't download them again."
        )

    def _update_buttons(self) -> None:
        busy = self.is_busy()
        spec = self.selected_model()
        downloaded = download.is_downloaded(self._service.models_root, spec)
        in_use = self._service.settings().model_id == spec.id and downloaded
        partial = download.partial_bytes(self._service.models_root, spec)
        self.action_btn.setText(
            "In use" if in_use else "Use this model" if downloaded
            else "Resume download" if partial else "Download and set up"
        )
        engine_ok = self._service.engine is not None
        self.action_btn.setEnabled(not busy and not in_use and engine_ok)
        self.cancel_btn.setVisible(busy and self._task_kind is not _Task.HARDWARE)
        self.speed_btn.setEnabled(not busy and in_use)
        self.delete_btn.setEnabled(not busy and (downloaded or partial > 0))
        self.back_btn.setVisible(self._service.ready)
        self.start_caption.setVisible(self._service.ready)
        self.back_btn.setEnabled(not busy)
        for card in self.cards.values():
            card.setEnabled(not busy)
        self.device_combo.setEnabled(not busy)
        if not engine_ok:
            self.progress_label.setText(self._service.unavailable_reason() or "")
        self._refresh_status()

    # ---- download and speed check -------------------------------------------------------

    def _start_selected(self) -> None:
        spec = self.selected_model()
        root = self._service.models_root
        if download.is_downloaded(root, spec):
            self._use(spec)
            return
        needed = spec.download_size - download.partial_bytes(root, spec)
        if self._hw and self._hw.free_disk < needed:
            QMessageBox.warning(
                self, "Not enough disk space",
                f"{spec.display_name} needs {_gb(spec.download_size)}, but only "
                f"{_gb(self._hw.free_disk)} is free.",
            )
            return
        started = time.monotonic()
        first = download.partial_bytes(root, spec)

        def work(cancel: threading.Event, progress: Callable[[str], None]) -> ModelSpec:
            def on_bytes(done: int, total: int) -> None:
                elapsed = max(time.monotonic() - started, 0.1)
                rate = (done - first) / elapsed
                left = (total - done) / rate if rate > 0 else 0
                progress(f"{done}|{total}|{rate}|{left}")

            download.download_model(root, spec, on_bytes, cancel)
            return spec

        self.progress.setRange(0, 1000)
        self.progress.setValue(int(first / spec.download_size * 1000))
        self.progress.setFormat(f"{first / GB:.2f} of {spec.download_size / GB:.2f} GB")
        self.result_label.clear()
        self.progress_label.setText("Starting download…")
        self._start_task(_Task.DOWNLOAD, BackgroundTask(work, "model download"),
                         self._downloaded, on_progress=self._download_progress)

    def _download_progress(self, message: str) -> None:
        done, total, rate, left = (float(x) for x in message.split("|"))
        self.progress.setValue(int(done / total * 1000))
        self.progress.setFormat(f"{done / GB:.2f} of {total / GB:.2f} GB")
        speed = f"{rate / 1_000_000:.1f} MB/s" if rate else ""
        remaining = f", about {_duration(left)} left" if left > 0 else ""
        self.progress_label.setText(f"{speed}{remaining}")

    def _downloaded(self, spec: object) -> None:
        assert isinstance(spec, ModelSpec)
        self.status_message.emit(f"Downloaded and verified {spec.display_name}.")
        self._use(spec)

    def _use(self, spec: ModelSpec) -> None:
        self._service.save_settings(LlmSettings(
            model_id=spec.id,
            device=self.device_combo.currentData() or CPU,
            device_name=self._device_name(self.device_combo.currentData() or CPU),
        ))
        self._refresh_models()
        self._update_buttons()
        self._run_speed_check()

    def _run_speed_check(self) -> None:
        hw = self._hw
        if hw is None or not self._service.ready:
            return
        devices = speedcheck.candidate_devices(hw)
        chosen = self.device_combo.currentData()
        if chosen and chosen not in [d for d, _ in devices]:  # the user picked another device
            devices = [(chosen, self.device_combo.currentText())]
        service = self._service

        def work(
            cancel: threading.Event, progress: Callable[[str], None]
        ) -> list[speedcheck.SpeedResult]:
            return speedcheck.run(service, devices, cancel, progress)

        self.progress.setRange(0, 0)  # busy indicator
        self.progress.setFormat("")
        self.result_label.clear()
        self.progress_label.setText("Loading the model…")
        self._start_task(_Task.SPEED, BackgroundTask(work, "speed check"), self._speed_checked)

    def _speed_checked(self, results: object) -> None:
        assert isinstance(results, list)
        best = speedcheck.best(results)
        lines = []
        for r in results:
            if r.error:
                lines.append(f"<li>{r.device_label}: failed. {r.error}</li>")
            else:
                lines.append(f"<li>{r.device_label}: read {r.correct} of {r.total} test events "
                             f"correctly in {r.seconds:.0f} s</li>")
        settings = self._service.settings()
        self.progress_label.clear()
        if best is None:
            self._failed = _Task.SPEED
            spec = settings.model
            self.result_label.setText(
                f"<ul>{''.join(lines)}</ul>"
                f"{spec.display_name if spec else 'This model'} may still work, but results "
                "could be poor. If it failed with a memory error, try a lighter model."
            )
            self._refresh_status()
            return
        settings.device = best.device
        settings.device_name = self._device_name(best.device)
        settings.seconds_per_event = best.seconds_per_event
        settings.image_seconds = best.image_seconds
        self._service.save_settings(settings)
        index = self.device_combo.findData(best.device)
        if index >= 0:
            self.device_combo.setCurrentIndex(index)
        self.result_label.setText(
            f"<ul>{''.join(lines)}</ul>A small flyer should take about "
            f"{_duration(best.estimate(8))}."
        )
        self._refresh_models()

    def _delete_selected(self) -> None:
        spec = self.selected_model()
        answer = QMessageBox.question(
            self, "Delete model",
            f"Delete the downloaded {spec.display_name} ({_gb(spec.download_size)})? "
            "You can download it again later.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if self._service.settings().model_id == spec.id:
            self._service.shutdown()  # release the files
            self._service.save_settings(LlmSettings())
        download.delete_model(self._service.models_root, spec)
        self.status_message.emit(f"Deleted {spec.display_name}.")
        self.result_label.clear()
        self._refresh_models()
        self._update_buttons()

    # ---- task plumbing ------------------------------------------------------------------

    def _start_task(
        self,
        kind: _Task,
        task: BackgroundTask,
        on_success: Callable[[object], None],
        on_progress: Callable[[str], None] | None = None,
        show_progress: bool = True,
    ) -> None:
        task.deliver_to(
            self,
            succeeded=on_success,
            progress=on_progress or self.progress_label.setText,
            failed=lambda error: self._task_failed(kind, error),
            cancelled=lambda: self.progress_label.setText("Cancelled."),
            done=lambda: self._task_done(task),
        )
        self._task, self._task_kind, self._failed = task, kind, None
        self.progress.setVisible(show_progress)
        self._update_buttons()
        QThreadPool.globalInstance().start(task)

    def _task_failed(self, kind: _Task, error: str) -> None:
        self._failed = kind
        self.progress_label.clear()
        self.result_label.setText(f"<b>Something went wrong.</b> {error}")

    def _task_done(self, task: BackgroundTask) -> None:
        if self._task is not task:
            return  # a follow-up task (e.g. the speed check after a download) is running
        self._task = self._task_kind = None
        self.progress.hide()
        self._refresh_models()
        self._update_buttons()

    def _cancel(self) -> None:
        if self._task:
            self._task.cancel()
            self.progress_label.setText("Cancelling…")

    def is_busy(self) -> bool:
        return self._task is not None

    def cancel_and_wait(self) -> None:
        if self._task:
            self._task.cancel()
            QThreadPool.globalInstance().waitForDone(15_000)
