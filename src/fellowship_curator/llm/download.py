"""Download a model's files: resumable, cancellable, and checked against the pinned SHA-256.

Each file is written to `<name>.part` and only renamed into place once its checksum
matches, so a file without `.part` is always complete and correct.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import threading
from collections.abc import Callable
from pathlib import Path

import httpx

from fellowship_curator import APP_NAME, __version__
from fellowship_curator.llm.catalog import ModelFile, ModelSpec

log = logging.getLogger(__name__)

CHUNK = 1 << 20

# (bytes done across all files, total bytes)
type Progress = Callable[[int, int], None]


class DownloadCancelled(Exception):
    pass


class ChecksumMismatch(Exception):
    pass


def model_dir(models_root: Path, spec: ModelSpec) -> Path:
    return models_root / spec.folder


def is_downloaded(models_root: Path, spec: ModelSpec) -> bool:
    folder = model_dir(models_root, spec)
    return all(
        (folder / f.name).is_file() and (folder / f.name).stat().st_size == f.size
        for f in spec.files
    )


def partial_bytes(models_root: Path, spec: ModelSpec) -> int:
    """Bytes already on disk (finished files plus partial ones), for "resume" display."""
    folder = model_dir(models_root, spec)
    done = 0
    for f in spec.files:
        for candidate in (folder / f.name, folder / f"{f.name}.part"):
            if candidate.is_file():
                done += min(candidate.stat().st_size, f.size)
                break
    return done


def delete_model(models_root: Path, spec: ModelSpec) -> None:
    folder = model_dir(models_root, spec)
    for f in spec.files:
        for path in (folder / f.name, folder / f"{f.name}.part"):
            path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # not empty (something else in there) or gone
        folder.rmdir()


def download_model(
    models_root: Path,
    spec: ModelSpec,
    progress: Progress,
    cancel: threading.Event,
    client: httpx.Client | None = None,
) -> None:
    folder = model_dir(models_root, spec)
    folder.mkdir(parents=True, exist_ok=True)
    total = spec.download_size
    owns_client = client is None
    http = client or httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(60, connect=30),
        headers={"User-Agent": f"{APP_NAME}/{__version__}"},
    )
    try:
        done_before = 0
        for file in spec.files:
            _download_file(http, spec.url(file), folder, file, done_before, total, progress,
                           cancel)
            done_before += file.size
        progress(total, total)
    finally:
        if owns_client:
            http.close()


def _download_file(
    http: httpx.Client,
    url: str,
    folder: Path,
    file: ModelFile,
    offset: int,
    total: int,
    progress: Progress,
    cancel: threading.Event,
) -> None:
    final = folder / file.name
    if final.is_file() and final.stat().st_size == file.size:
        return  # verified when it was renamed into place
    part = folder / f"{file.name}.part"
    have = part.stat().st_size if part.is_file() else 0
    if have > file.size:
        part.unlink()
        have = 0

    digest = hashlib.sha256()
    if have:
        with part.open("rb") as existing:
            while chunk := existing.read(CHUNK):
                digest.update(chunk)

    if have < file.size:
        headers = {"Range": f"bytes={have}-"} if have else {}
        with http.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            if have and response.status_code != 206:  # server ignored the range: restart
                have, digest = 0, hashlib.sha256()
            with part.open("ab" if have else "wb") as out:
                for chunk in response.iter_bytes(CHUNK):
                    if cancel.is_set():
                        raise DownloadCancelled
                    out.write(chunk)
                    digest.update(chunk)
                    have += len(chunk)
                    progress(offset + have, total)

    if digest.hexdigest() != file.sha256:
        part.unlink(missing_ok=True)
        raise ChecksumMismatch(
            f"{file.name} didn't match its expected checksum (the download was corrupted). "
            "It has been deleted; try again."
        )
    part.replace(final)
    log.info("Downloaded and verified %s", final)
