"""Turning an image (or page text) into draft events with the local model.

The model answers in JSON constrained by a schema (the engine enforces it with a grammar),
so the output always parses. Prompt wording was tuned on real event-list images; see the
bake-off notes in README.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QImage

from fellowship_curator.llm.drafts import DraftEvent, dedupe, draft_from_model

MAX_WIDTH = 1280  # wider adds reading time without helping
MIN_WIDTH = 720  # small screenshots read better a little enlarged
TILE_HEIGHT = 1600  # taller images are read in overlapping parts
TILE_OVERLAP = 240
TEXT_CHUNK = 10_000  # characters of page text per request
MAX_OUTPUT_TOKENS = 6000

_NULLABLE = {"type": ["string", "null"]}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "start_date": {"type": "string"},
                    "end_date": _NULLABLE,
                    "start_time": _NULLABLE,
                    "end_time": _NULLABLE,
                    "location": _NULLABLE,
                    "cost": _NULLABLE,
                },
                "required": ["title", "start_date", "end_date", "start_time", "end_time",
                             "location", "cost"],
            },
        }
    },
    "required": ["events"],
}

SYSTEM = """You read event listings (flyers, social media posts, screenshots, web pages) and extract every event as JSON.
Rules:
- One entry per event.
- Separate dates are separate entries. "Lincoln Square 10, 17" under a November heading means two entries: November 10 and November 17. Only a dash, "to", "through" or "thru" makes a range: "November 7-8" or "Friday-Sunday" is ONE entry with start_date and end_date.
- Dates are YYYY-MM-DD. Listings usually omit the year: use the year that puts the date closest to the reference date. A bare day name means the first such day on or after the reference date, unless a heading gives the date.
- A heading (e.g. "Saturday, 11/7", "November", or "Friday- Sunday") applies to the events listed under it.
- start_time / end_time: 24-hour HH:MM, only when the listing states a time; otherwise null.
- cost: "Free" if stated free, the amount if given (e.g. "$15"), "Paid" if only marked ($) without an amount, otherwise null.
- location: the venue or area if stated (often after "@"), otherwise null. Don't repeat the title as the location.
- title: the event name as written, without the date or cost marker.
- Ignore text that isn't an event: account handles, "swipe for part 2", the post's own title, ads.
- Never invent details; use null when the listing doesn't say."""


class UnreadableImage(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Part:
    """One request's worth of input: a PNG image or a chunk of text."""

    png: bytes | None = None
    text: str | None = None


def prepare_image(data: bytes) -> list[Part]:
    """Decode any image Qt can read (PNG, JPEG, WebP, BMP, GIF...), scale it to a size
    the model reads well, and split very tall ones (full-page screenshots) into parts."""
    image = QImage.fromData(QByteArray(data))
    if image.isNull():
        raise UnreadableImage("That file isn't an image this app can read.")
    image = image.convertToFormat(QImage.Format.Format_RGB888)
    if image.width() > MAX_WIDTH:
        image = image.scaledToWidth(MAX_WIDTH, Qt.TransformationMode.SmoothTransformation)
    elif image.width() < MIN_WIDTH:
        image = image.scaledToWidth(MIN_WIDTH, Qt.TransformationMode.SmoothTransformation)
    if image.height() <= TILE_HEIGHT + TILE_OVERLAP:
        return [Part(png=png_bytes(image))]
    parts = []
    top = 0
    while top < image.height():
        height = min(TILE_HEIGHT, image.height() - top)
        parts.append(Part(png=png_bytes(image.copy(0, top, image.width(), height))))
        if top + height >= image.height():
            break
        top += TILE_HEIGHT - TILE_OVERLAP
    return parts


def png_bytes(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")  # type: ignore[call-overload]  # stub says bytes; runtime wants str
    return bytes(buffer.data().data())


def prepare_text(text: str) -> list[Part]:
    """Split page text into chunks at paragraph breaks."""
    text = re.sub(r"\n{3,}", "\n\n", text.strip())
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        if current and len(current) + len(para) > TEXT_CHUNK:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{para}" if current else para
        while len(current) > TEXT_CHUNK:  # one enormous paragraph
            chunks.append(current[:TEXT_CHUNK])
            current = current[TEXT_CHUNK:]
    if current:
        chunks.append(current)
    return [Part(text=c) for c in chunks]


def request_body(part: Part, reference: date, index: int = 0, count: int = 1) -> dict[str, Any]:
    where = f" This is part {index + 1} of {count} of one long listing." if count > 1 else ""
    intro = f"Reference date: {reference:%A}, {reference.isoformat()}.{where} "
    content: list[dict[str, Any]]
    if part.png is not None:
        content = [
            {"type": "text", "text": intro + "Extract every event in this image."},
            {"type": "image_url", "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(part.png).decode()}},
        ]
    else:
        content = [{"type": "text",
                    "text": f"{intro}Extract every event in this text:\n\n{part.text}"}]
    return {
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}],
        "temperature": 0,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "events", "schema": SCHEMA}},
        "chat_template_kwargs": {"enable_thinking": False},
    }


def parse_response(content: str) -> list[DraftEvent]:
    try:
        items = json.loads(content)["events"]
    except (json.JSONDecodeError, KeyError, TypeError):
        # Cut off mid-list (hit the output limit): keep every complete entry.
        items = [json.loads(m) for m in re.findall(r"\{[^{}]*\}", content)
                 if _loads_ok(m)]
    return [draft_from_model(i) for i in items if isinstance(i, dict)]


def _loads_ok(text: str) -> bool:
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return False
    return True


def events_so_far(partial: str) -> int:
    return partial.count('"title"')


# Runs one request: (body, on_stream(text, tokens)) -> response content
type Generate = Callable[[dict[str, Any], Callable[[str, int], None]], str]


def extract(
    parts: list[Part],
    reference: date,
    generate: Generate,
    progress: Callable[[str], None] = lambda message: None,
) -> list[DraftEvent]:
    drafts: list[DraftEvent] = []
    for index, part in enumerate(parts):
        prefix = f"Part {index + 1} of {len(parts)}: " if len(parts) > 1 else ""
        progress(prefix + ("Reading the image…" if part.png else "Reading the text…"))

        last = [-1]

        def on_stream(text: str, tokens: int, prefix: str = prefix, last: list[int] = last) -> None:
            found = len(drafts) + events_so_far(text)
            if found != last[0]:  # report each new event, not every word
                last[0] = found
                progress(f"{prefix}Writing events… {found} found so far")

        content = generate(request_body(part, reference, index, len(parts)), on_stream)
        drafts.extend(parse_response(content))
    return dedupe(drafts)
