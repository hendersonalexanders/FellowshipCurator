"""Model setup: shows this computer's hardware, recommends a model, downloads it, and
runs a quick speed check to pick the fastest place to run it (graphics card or processor).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from PySide6.QtCore import Qt, QThreadPool, Signal
from PySide6.QtGui import QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QBoxLayout,
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QFrame,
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
from fellowship_curator.llm.catalog import BY_ID, MODELS, ModelSpec, fits, recommend
from fellowship_curator.llm.hardware import Hardware
from fellowship_curator.llm.service import LlmService
from fellowship_curator.llm.settings import CPU, LlmSettings
from fellowship_curator.ui.workers import BackgroundTask

GB = 1_000_000_000


def _gb(n: int) -> str:
    return f"{n / GB:.1f} GB"


def _mem(n: int) -> str:
    """Memory the way Windows shows it (a "16 GB" stick is 16 GiB)."""
    return f"{n / 1024**3:.0f} GB"


def _minutes(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} seconds"
    return f"{seconds / 60:.0f} minutes"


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

# Content width follows the window: this share of it, within these bounds.
_WIDTH_SHARE = 0.8
_MIN_WIDTH, _MAX_WIDTH = 720, 1280
_SIDE_BY_SIDE_AT = 1050  # content at least this wide puts hardware and models side by side


def _badge(kind: str, text: str) -> QLabel:
    label = QLabel(text)
    rgb = _BADGES[kind]
    label.setStyleSheet(
        f"QLabel {{ background: rgba({rgb}, 0.18); border: 1px solid rgba({rgb}, 0.8);"
        " border-radius: 9px; padding: 1px 8px; }"
    )
    return label


class _ModelCard(QFrame):
    """One model choice: name, tier and size on the left, status badges on the right,
    the description underneath. Clicking anywhere on the card selects it."""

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
        self.tier_label.setStyleSheet("color: palette(placeholder-text);")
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
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        self.warning.setStyleSheet("color: rgb(210, 153, 34);")
        self.warning.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(4)
        layout.addLayout(top)
        for label in (self.blurb, self.warning):
            label.setContentsMargins(26, 0, 0, 0)  # line up under the name, past the bubble
            layout.addWidget(label)

    def set_status(self, badges: list[tuple[str, str]], warning: str | None) -> None:
        while self.badges.count():
            item = self.badges.takeAt(0)
            if item is not None and (widget := item.widget()):
                widget.deleteLater()
        for kind, text in badges:
            self.badges.addWidget(_badge(kind, text))
        self.warning.setText(f"⚠ {warning}" if warning else "")
        self.warning.setVisible(bool(warning))
        self.setToolTip(warning or "")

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


class SetupPage(QWidget):
    done = Signal()  # a model is ready; go to parsing
    status_message = Signal(str)

    def __init__(self, service: LlmService) -> None:
        super().__init__()
        self._service = service
        self._hw: Hardware | None = None
        self._task: BackgroundTask | None = None
        self._recommended: ModelSpec | None = None
        self._radios: dict[str, QRadioButton] = {}
        self.cards: dict[str, _ModelCard] = {}

        title = QLabel("<h2>Set up LLM Parsing</h2>")
        intro = QLabel(
            "LLM Parsing reads event lists from images and screenshots using an AI model that "
            "runs entirely on this computer: free, private, and offline once downloaded. "
            "Pick a model below; it downloads once and is kept for later."
        )
        intro.setWordWrap(True)

        self.hardware_box = QGroupBox("This computer")
        self.hardware_form = QFormLayout(self.hardware_box)
        self.hardware_form.addRow(QLabel("Checking hardware…"))

        self.models_box = QGroupBox("Model")
        self.models_layout = QVBoxLayout(self.models_box)
        self.models_layout.setSpacing(8)
        self.model_group = QButtonGroup(self)
        self.model_group.idToggled.connect(lambda *_: self._update_buttons())
        self.recommend_label = QLabel()
        self.recommend_label.setWordWrap(True)
        self.models_layout.addWidget(self.recommend_label)
        for index, spec in enumerate(MODELS):
            card = _ModelCard(spec)
            self.cards[spec.id] = card
            self._radios[spec.id] = card.radio
            self.model_group.addButton(card.radio, index)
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
        self.back_btn = QPushButton("Back to parsing")
        self.back_btn.clicked.connect(self.done.emit)
        buttons = QHBoxLayout()
        for button in (self.action_btn, self.cancel_btn, self.speed_btn, self.delete_btn):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.back_btn)

        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.progress.hide()
        self.progress_label = QLabel()
        self.progress_label.setWordWrap(True)
        self.result_label = QLabel()
        self.result_label.setWordWrap(True)
        self.result_label.setTextFormat(Qt.TextFormat.RichText)

        # Hardware and models sit side by side when there's room, stacked otherwise.
        self.columns = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.columns.setSpacing(12)
        self.columns.addWidget(self.hardware_box, 2, Qt.AlignmentFlag.AlignTop)
        self.columns.addWidget(self.models_box, 3)

        # The page's content is a centered column whose width follows the window.
        self.content = QWidget()
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(title)
        layout.addWidget(intro)
        layout.addSpacing(6)
        layout.addLayout(self.columns)
        layout.addLayout(buttons)
        layout.addWidget(self.progress)
        layout.addWidget(self.progress_label)
        layout.addWidget(self.result_label)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.content)
        row.addStretch(1)
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(24, 16, 24, 16)
        page_layout.addStretch(1)  # sits a little above center when the window is tall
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

        self._start_task(BackgroundTask(work, "hardware check"), self._hardware_ready,
                         show_progress=False)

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
                self.hardware_form.addRow("Graphics:", QLabel(f"{gpu.name} ({kind})"))
        else:
            self.hardware_form.addRow("Graphics:", QLabel("None usable found"))
        self.hardware_form.addRow("Free disk space:", QLabel(_gb(hw.free_disk)))

        rec = recommend(hw)
        self._recommended = rec.model
        self.recommend_label.setText(f"<b>Recommended: {rec.model.display_name}.</b> {rec.reason}")
        self._fill_devices(hw)
        self._refresh_models()
        current = self._service.settings().model
        self._radios[(current or rec.model).id].setChecked(True)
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

    def _device_chosen(self) -> None:
        settings = self._service.settings()
        if settings.model_id:
            settings.device = self.device_combo.currentData()
            settings.device_name = self.device_combo.currentText()
            settings.seconds_per_event = None
            self._service.save_settings(settings)
            self.status_message.emit(f"LLM parsing will run on {settings.device_name}.")

    # ---- models -------------------------------------------------------------------------

    def selected_model(self) -> ModelSpec:
        checked = self.model_group.checkedId()
        return MODELS[checked] if checked >= 0 else (self._recommended or BY_ID["qwen3vl-4b"])

    def _refresh_models(self) -> None:
        current = self._service.settings().model_id
        root = self._service.models_root
        for spec in MODELS:
            badges = []
            if spec is self._recommended:
                badges.append(("recommended", "★ Recommended"))
            if download.is_downloaded(root, spec):
                badges.append(("in-use", "In use") if spec.id == current
                              else ("downloaded", "✓ Downloaded"))
            elif (have := download.partial_bytes(root, spec)) > 0:
                badges.append(("partial", f"{have / spec.download_size:.0%} downloaded"))
            warning = fits(spec, self._hw) if self._hw else None
            self.cards[spec.id].set_status(badges, warning)

    def _update_buttons(self) -> None:
        busy = self.is_busy()
        spec = self.selected_model()
        downloaded = download.is_downloaded(self._service.models_root, spec)
        in_use = self._service.settings().model_id == spec.id and downloaded
        self.action_btn.setText(
            "In use" if in_use else "Use this model" if downloaded else "Download and set up"
        )
        engine_ok = self._service.engine is not None
        self.action_btn.setEnabled(not busy and not in_use and engine_ok)
        self.cancel_btn.setVisible(busy)
        self.speed_btn.setEnabled(not busy and in_use)
        self.delete_btn.setEnabled(not busy and (downloaded or download.partial_bytes(
            self._service.models_root, spec) > 0))
        self.back_btn.setVisible(self._service.ready)
        self.back_btn.setEnabled(not busy)
        self.models_box.setEnabled(not busy)
        if not engine_ok:
            self.progress_label.setText(self._service.unavailable_reason() or "")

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
        self.result_label.clear()
        self._start_task(BackgroundTask(work, "model download"), self._downloaded,
                         on_progress=self._download_progress)
        self.progress_label.setText(f"Downloading {spec.display_name}…")

    def _download_progress(self, message: str) -> None:
        done, total, rate, left = (float(x) for x in message.split("|"))
        self.progress.setValue(int(done / total * 1000))
        self.progress.setFormat(f"{done / GB:.2f} of {total / GB:.2f} GB")
        speed = f"{rate / 1_000_000:.1f} MB/s" if rate else ""
        remaining = f", about {_minutes(left)} left" if left > 0 else ""
        self.progress_label.setText(f"Downloading… {speed}{remaining}")

    def _downloaded(self, spec: object) -> None:
        assert isinstance(spec, ModelSpec)
        self.status_message.emit(f"Downloaded and verified {spec.display_name}.")
        self._use(spec)

    def _use(self, spec: ModelSpec) -> None:
        self._service.save_settings(LlmSettings(
            model_id=spec.id,
            device=self.device_combo.currentData() or CPU,
            device_name=self.device_combo.currentText(),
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
        self.progress_label.setText("Speed check: reading a small test flyer…")
        self._start_task(BackgroundTask(work, "speed check"), self._speed_checked)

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
        if best is None:
            spec = settings.model
            self.result_label.setText(
                f"<b>The speed check didn't go well.</b><ul>{''.join(lines)}</ul>"
                f"{spec.display_name if spec else 'This model'} may still work, but results "
                "could be poor. If it failed with a memory error, try a lighter model."
            )
            self._update_buttons()
            return
        settings.device = best.device
        settings.device_name = best.device_label
        settings.seconds_per_event = best.seconds_per_event
        self._service.save_settings(settings)
        index = self.device_combo.findData(best.device)
        if index >= 0:
            self.device_combo.setCurrentIndex(index)
        self.result_label.setText(
            f"<b>Ready.</b> Using {best.device_label}.<ul>{''.join(lines)}</ul>"
            f"A small flyer should take about {_minutes(best.estimate(8))}, and a long list "
            f"of 30 events about {_minutes(best.estimate(30))}."
        )
        self._refresh_models()
        self._update_buttons()
        self.back_btn.setText("Start parsing")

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
        self._refresh_models()
        self._update_buttons()

    # ---- task plumbing ------------------------------------------------------------------

    def _start_task(
        self,
        task: BackgroundTask,
        on_success: Callable[[object], None],
        on_progress: Callable[[str], None] | None = None,
        show_progress: bool = True,
    ) -> None:
        task.deliver_to(
            self,
            succeeded=on_success,
            progress=on_progress or self.progress_label.setText,
            failed=self._task_failed,
            cancelled=lambda: self.progress_label.setText("Cancelled."),
            done=lambda: self._task_done(task),
        )
        self._task = task
        self.progress.setVisible(show_progress)
        self._update_buttons()
        QThreadPool.globalInstance().start(task)

    def _task_failed(self, error: str) -> None:
        self.progress_label.setText("")
        self.result_label.setText(f"<b>Something went wrong.</b> {error}")

    def _task_done(self, task: BackgroundTask) -> None:
        if self._task is not task:
            return  # a follow-up task (e.g. the speed check after a download) is running
        self._task = None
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
