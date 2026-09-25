"""Shared HTTP client that keeps scraping gentle: identified, slow, robots-aware."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from fellowship_curator import APP_NAME, __version__

USER_AGENT = (
    f"{APP_NAME.replace(' ', '')}/{__version__}"
    " (personal event aggregator; manual low-frequency runs)"
)


class RobotsDisallowed(RuntimeError):
    pass


class PoliteClient:
    """Wraps httpx.Client with a per-request delay, robots.txt checks, and a single retry."""

    def __init__(
        self,
        *,
        min_delay: float = 2.0,
        max_delay: float = 5.0,
        timeout: float = 20.0,
        respect_robots: bool = True,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = httpx.Client(
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )
        self._min_delay = min_delay
        self._max_delay = max_delay
        self._respect_robots = respect_robots
        self._sleep = sleep
        self._robots: dict[str, RobotFileParser | None] = {}
        self._last_request: float | None = None

    def __enter__(self) -> PoliteClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def get(self, url: str, **kwargs: object) -> httpx.Response:
        if self._respect_robots and not self._allowed(url):
            raise RobotsDisallowed(f"robots.txt disallows {url}")
        response = self._request(url, **kwargs)
        response.raise_for_status()
        return response

    def get_text(self, url: str, **kwargs: object) -> str:
        return self.get(url, **kwargs).text

    def _request(self, url: str, **kwargs: object) -> httpx.Response:
        for attempt in range(2):
            self._throttle()
            try:
                response = self._client.get(url, **kwargs)  # type: ignore[arg-type]
            except httpx.TransportError:
                if attempt == 1:
                    raise
                continue
            if response.status_code < 500 or attempt == 1:
                return response
        raise AssertionError("unreachable")

    def _throttle(self) -> None:
        if self._last_request is not None:
            wait = random.uniform(self._min_delay, self._max_delay)
            elapsed = time.monotonic() - self._last_request
            if elapsed < wait:
                self._sleep(wait - elapsed)
        self._last_request = time.monotonic()

    def _allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            self._robots[origin] = self._load_robots(origin)
        parser = self._robots[origin]
        return parser is None or parser.can_fetch(USER_AGENT, url)

    def _load_robots(self, origin: str) -> RobotFileParser | None:
        try:
            response = self._request(f"{origin}/robots.txt")
        except httpx.HTTPError:
            return None
        if response.status_code >= 400:
            return None  # no robots.txt: everything allowed
        parser = RobotFileParser()
        parser.parse(response.text.splitlines())
        return parser
