"""A quick test run after setup: read a small made-up flyer on each device worth trying,
check the answers, and time it. The fastest device that reads it correctly is kept.

The flyer is drawn at runtime (no image file to ship), with fictional events.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter

from fellowship_curator.llm.drafts import same_event
from fellowship_curator.llm.engine import EngineConfig
from fellowship_curator.llm.extract import parse_response, png_bytes, prepare_image, request_body
from fellowship_curator.llm.hardware import Hardware
from fellowship_curator.llm.service import LlmService
from fellowship_curator.llm.settings import CPU

REFERENCE = date(2027, 3, 2)
FLYER_LINES = [
    ("title", "SPRING HAPPENINGS"),
    ("heading", "Saturday, 3/6"),
    ("item", "• Maple Street Book Swap @ Elm Library (Free)"),
    ("item", "• Community Chili Cook-off, 12-3pm @ Oak Park ($)"),
    ("heading", "Sunday, 3/7"),
    ("item", "• Riverside Bird Walk, 8am @ Riverside Trail"),
    ("heading", "March 12-14"),
    ("item", "• Northside Craft Fair @ Union Hall ($10)"),
]
EXPECTED = [
    ("Maple Street Book Swap", date(2027, 3, 6), None),
    ("Community Chili Cook-off", date(2027, 3, 6), None),
    ("Riverside Bird Walk", date(2027, 3, 7), None),
    ("Northside Craft Fair", date(2027, 3, 12), date(2027, 3, 14)),
]
# A typical event-list image is about this many times the flyer's reading work.
TYPICAL_IMAGE_SCALE = 1.4


def draw_flyer() -> bytes:
    image = QImage(900, 760, QImage.Format.Format_RGB888)
    image.fill(QColor("#fdf6e3"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    y = 50
    for kind, text in FLYER_LINES:
        font = QFont("Segoe UI", {"title": 38, "heading": 26, "item": 21}[kind])
        font.setBold(kind != "item")
        painter.setFont(font)
        painter.setPen(QColor("#073642" if kind != "heading" else "#b58900"))
        height = {"title": 100, "heading": 70, "item": 60}[kind]
        if kind == "heading":
            y += 15
        painter.drawText(QRect(50, y, 820, height), int(Qt.AlignmentFlag.AlignLeft), text)
        y += height
    painter.end()

    return png_bytes(image)


@dataclass(frozen=True, slots=True)
class SpeedResult:
    device: str
    device_label: str
    correct: int
    total: int
    seconds: float
    seconds_per_event: float
    image_seconds: float  # estimated reading time for a typical list image
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and self.correct >= self.total - 1

    def estimate(self, events: int) -> float:
        return self.image_seconds + events * self.seconds_per_event


def candidate_devices(hw: Hardware) -> list[tuple[str, str]]:
    """(device, label) pairs worth timing. A real graphics card always beats the processor,
    so it's tried alone; otherwise the processor and any built-in GPU race."""
    gpu = hw.best_dedicated_gpu
    if gpu is not None and gpu.memory >= 3 * 1024**3:
        return [(gpu.device, gpu.name)]
    return [(CPU, hw.cpu_name)] + [(g.device, f"{g.name} (built-in)") for g in hw.integrated_gpus]


def run(
    service: LlmService,
    devices: list[tuple[str, str]],
    cancel: threading.Event,
    progress: Callable[[str], None],
) -> list[SpeedResult]:
    from fellowship_curator.llm.engine import Cancelled, EngineError

    assert service.engine is not None
    parts = prepare_image(draw_flyer())
    body = request_body(parts[0], REFERENCE)
    results = []
    for device, label in devices:
        config: EngineConfig = service.config(device)
        try:
            progress(f"Loading the model on {label}…")
            started = time.monotonic()
            generation = service.engine.generate(
                config, body, cancel,
                on_stream=_stream_progress(progress, label),
            )
            elapsed = time.monotonic() - started
        except Cancelled:
            raise
        except EngineError as exc:
            results.append(SpeedResult(device, label, 0, len(EXPECTED), 0, 0, 0, str(exc)))
            continue
        drafts = parse_response(generation.content)
        correct = sum(
            any(same_event(title, start, d.title, d.start_date) and d.end_date == end
                for d in drafts)
            for title, start, end in EXPECTED
        )
        per_event = generation.output_seconds / max(len(drafts), 1)
        results.append(SpeedResult(
            device, label, correct, len(EXPECTED), elapsed, per_event,
            generation.prompt_seconds * TYPICAL_IMAGE_SCALE,
        ))
    return results


def _stream_progress(progress: Callable[[str], None], label: str) -> Callable[[str, int], None]:
    def report(text: str, tokens: int) -> None:
        progress(f"Testing {label}: writing ({tokens} words so far)…")

    return report


def best(results: list[SpeedResult]) -> SpeedResult | None:
    working = [r for r in results if r.ok]
    return min(working, key=lambda r: r.estimate(30), default=None)
