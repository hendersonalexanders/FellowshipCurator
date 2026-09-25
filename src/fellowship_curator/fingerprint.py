"""Stable content hash used to detect whether a re-scraped event actually changed."""

import hashlib
import json
import re
from typing import Any

from fellowship_curator.models import ScrapedEvent

_WHITESPACE = re.compile(r"\s+")


def _normalize(value: Any) -> Any:
    if isinstance(value, str):
        return _WHITESPACE.sub(" ", value).strip()
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    return value


def fingerprint(event: ScrapedEvent) -> str:
    """Hash of the material fields. Whitespace-only differences do not count as changes."""
    payload = _normalize(event.to_payload())
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()
