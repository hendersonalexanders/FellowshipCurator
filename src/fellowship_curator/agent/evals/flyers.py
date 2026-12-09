"""Render an eval case's flyer to a PNG, so `--extract real` runs the whole pipeline,
image reading included. Plain and legible on purpose: these evals test the agent's
decisions, and the image reader has its own bake-off."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter

from fellowship_curator.agent.evals.cases import Flyer

WIDTH, HEIGHT, MARGIN = 900, 1200, 70


def ensure_gui() -> None:
    """Fonts need a Qt application object; make an offscreen one if there isn't one.
    The offscreen platform ships no fonts (every letter renders as an empty box), so on
    Windows point it at the system's."""
    if sys.platform == "win32":
        os.environ.setdefault("QT_QPA_FONTDIR",
                              str(Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"))
    if QGuiApplication.instance() is None:
        QGuiApplication(["evals", "-platform", "offscreen"])


def render_flyer(flyer: Flyer, folder: Path) -> Path:
    ensure_gui()
    folder.mkdir(parents=True, exist_ok=True)
    image = QImage(WIDTH, HEIGHT, QImage.Format.Format_RGB32)
    image.fill(QColor("#fffaf0"))
    painter = QPainter(image)
    try:
        painter.setPen(QColor("#7a1f1f"))
        heading = QFont("Arial", 44, QFont.Weight.Bold)
        painter.setFont(heading)
        box = QRect(MARGIN, MARGIN, WIDTH - 2 * MARGIN, 260)
        flags = int(Qt.AlignmentFlag.AlignHCenter) | int(Qt.TextFlag.TextWordWrap)
        used = painter.boundingRect(box, flags, flyer.heading)
        painter.drawText(box, flags, flyer.heading)

        painter.setPen(QColor("#222222"))
        painter.setFont(QFont("Arial", 24))
        y = used.bottom() + 60
        for line in flyer.lines:
            box = QRect(MARGIN, y, WIDTH - 2 * MARGIN, HEIGHT - y - MARGIN)
            used = painter.boundingRect(box, flags, line)
            painter.drawText(box, flags, line)
            y = used.bottom() + 34
    finally:
        painter.end()
    path = folder / flyer.name
    if not image.save(str(path)):  # format from the .png suffix
        raise OSError(f"Couldn't write {path}")
    return path
