"""Running the bundled llama.cpp server (`llama-server.exe`) on this computer.

The engine is started on demand, listens on 127.0.0.1 only, and is stopped after a few
idle minutes so the model's memory (several GB) is given back. Requests are serialized:
the UI tab, integrations and the agent share one engine. On Windows the process is put in a job
object that kills it if the app exits or crashes, so it can never be left running.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from fellowship_curator.llm.catalog import ModelSpec
from fellowship_curator.llm.download import model_dir
from fellowship_curator.llm.hardware import NO_WINDOW
from fellowship_curator.llm.settings import CPU

log = logging.getLogger(__name__)

ENGINE_ENV = "FELLOWSHIP_LLM_ENGINE"
EXE_NAME = "llama-server.exe" if sys.platform == "win32" else "llama-server"
CONTEXT = 8192  # one image (~1.5k tokens) plus a long list of events written back
IDLE_TIMEOUT = 10 * 60
LOAD_TIMEOUT = 10 * 60
_OOM_MARKERS = ("out of memory", "outofdevicememory", "failed to allocate", "unable to allocate",
                "cudamalloc failed", "not enough memory")


class EngineError(Exception):
    """Something the user should be told, in plain words."""


class OutOfMemory(EngineError):
    pass


class EngineRefused(EngineError):
    """The engine answered with an error status, e.g. 400 for a prompt over its context."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"The engine refused the request: {detail[:500]}")
        self.status = status
        self.detail = detail


class Cancelled(Exception):
    pass


def find_engine() -> Path | None:
    """The bundled engine: next to the packaged app, or engine/ in a source checkout
    (packaging/fetch_engine.py puts it there). FELLOWSHIP_LLM_ENGINE overrides both."""
    candidates = []
    if override := os.environ.get(ENGINE_ENV):
        path = Path(override)
        candidates.append(path / EXE_NAME if path.is_dir() else path)
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).parent / "engine" / EXE_NAME)
    candidates.append(Path(__file__).resolve().parents[3] / "engine" / EXE_NAME)
    return next((p for p in candidates if p.is_file()), None)


@dataclass(frozen=True, slots=True)
class EngineConfig:
    model: ModelSpec
    models_root: Path
    device: str  # "Vulkan0", ... or CPU

    def args(self, exe: Path, port: int) -> list[str]:
        folder = model_dir(self.models_root, self.model)
        args = [
            str(exe),
            "-m", str(folder / self.model.weights.name),
            "--mmproj", str(folder / self.model.projector.name),
            "--host", "127.0.0.1", "--port", str(port),
            "-c", str(CONTEXT), "-np", "1", "--no-webui",
            "--device", self.device,
        ]
        if self.device == CPU:
            args.append("--no-mmproj-offload")
        # On a graphics card, leave the layer count unset: the engine's --fit (on by
        # default) puts as much as fits in video memory and runs the rest on the processor.
        return args


@dataclass(frozen=True, slots=True)
class Generation:
    content: str
    prompt_tokens: int
    output_tokens: int
    seconds: float  # whole request
    prompt_seconds: float  # reading the image/text
    output_seconds: float  # writing the answer
    finish_reason: str = ""  # "stop" when done; "length" when it ran out of room

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"


# Called while the model writes: (output so far, tokens so far)
type StreamProgress = Callable[[str, int], None]


class Engine:
    """Two locks: `_request_lock` serializes requests (one at a time, possibly minutes
    long); `_state_lock` guards the process handle and is only ever held briefly, so
    `stop()` never waits for a request to finish."""

    def __init__(self, exe: Path, log_file: Path, idle_timeout: float = IDLE_TIMEOUT) -> None:
        self.exe = exe
        self._log_file = log_file
        self._idle_timeout = idle_timeout
        self._request_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._config: EngineConfig | None = None
        self._port = 0
        self._idle: threading.Timer | None = None
        self._job = _KillOnCloseJob() if sys.platform == "win32" else None

    @property
    def running_config(self) -> EngineConfig | None:
        with self._state_lock:
            return self._config if self._proc and self._proc.poll() is None else None

    def generate(
        self,
        config: EngineConfig,
        body: dict[str, Any],
        cancel: threading.Event,
        on_loading: Callable[[], None] = lambda: None,
        on_stream: StreamProgress = lambda text, n: None,
    ) -> Generation:
        """Run one chat completion (streamed, so it can be cancelled and report progress)."""
        with self._request_lock:
            self._set_idle_timer(None)
            try:
                if self.running_config != config:
                    on_loading()
                    self._start(config, cancel)
                return self._stream(dict(body, stream=True), cancel, on_stream)
            finally:
                self._set_idle_timer(self._idle_timeout)

    def complete(
        self,
        config: EngineConfig,
        body: dict[str, Any],
        cancel: threading.Event,
        on_loading: Callable[[], None] = lambda: None,
    ) -> dict[str, Any]:
        """Run one chat completion without streaming and return the engine's JSON reply.
        The agent uses this: it needs the whole message, tool calls included, at once.
        Shares the loaded model with parsing, so the two never hold two models at once."""
        with self._request_lock:
            self._set_idle_timer(None)
            try:
                if self.running_config != config:
                    on_loading()
                    self._start(config, cancel)
                return self._post(dict(body, stream=False), cancel)
            finally:
                self._set_idle_timer(self._idle_timeout)

    def stop(self) -> None:
        """Stop the engine now, even mid-request (that request then fails or cancels)."""
        self._set_idle_timer(None)
        with self._state_lock:
            proc, self._proc, self._config = self._proc, None, None
        if proc and proc.poll() is None:
            log.info("Stopping the LLM engine")
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()

    # ---- process ------------------------------------------------------------------------

    def _start(self, config: EngineConfig, cancel: threading.Event) -> None:
        self.stop()
        port = _free_port()
        args = config.args(self.exe, port)
        log.info("Starting the LLM engine: %s on %s", config.model.display_name, config.device)
        self._log_file.parent.mkdir(parents=True, exist_ok=True)
        with self._log_file.open("wb") as out:
            proc = subprocess.Popen(
                args, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                creationflags=NO_WINDOW if sys.platform == "win32" else 0,
            )
        if self._job:
            self._job.add(proc)
        with self._state_lock:
            self._proc, self._config, self._port = proc, config, port
        started = time.monotonic()
        while time.monotonic() - started < LOAD_TIMEOUT:
            if cancel.is_set():
                self.stop()
                raise Cancelled
            if proc.poll() is not None:
                self._forget(proc)
                raise self._failure(f"The engine stopped while loading (code {proc.returncode}).")
            try:
                if httpx.get(f"{self._url}/health", timeout=2).status_code == 200:
                    log.info("LLM engine ready in %.0fs", time.monotonic() - started)
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        self.stop()
        raise EngineError("The model took more than 10 minutes to load.")

    def _forget(self, proc: subprocess.Popen[bytes]) -> None:
        with self._state_lock:
            if self._proc is proc:
                self._proc = self._config = None

    @property
    def _url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def _failure(self, summary: str) -> EngineError:
        try:
            tail = self._log_file.read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            tail = ""
        log.error("%s Engine log tail:\n%s", summary, tail)
        if any(marker in tail.lower() for marker in _OOM_MARKERS):
            return OutOfMemory(
                "The computer ran out of memory running this model. Close other apps, or "
                "pick a lighter model (or the processor instead of the graphics card) in "
                "Model setup."
            )
        return EngineError(f"{summary} Details are in {self._log_file}.")

    def _stream(
        self, body: dict[str, Any], cancel: threading.Event, on_stream: StreamProgress
    ) -> Generation:
        parts: list[str] = []
        output_tokens = prompt_tokens = 0
        prompt_ms = output_ms = 0.0
        finish_reason = ""
        started = time.monotonic()
        proc = self._proc
        try:
            with _cancellable_client(cancel) as client, client.stream(
                "POST", f"{self._url}/v1/chat/completions", json=body
            ) as response:
                if response.status_code != 200:
                    response.read()
                    raise EngineRefused(response.status_code, response.text)
                for line in response.iter_lines():
                    if cancel.is_set():
                        raise Cancelled
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    chunk = json.loads(line[6:])
                    for choice in chunk.get("choices", []):
                        if text := (choice.get("delta") or {}).get("content"):
                            parts.append(text)
                            output_tokens += 1
                            on_stream("".join(parts), output_tokens)
                        finish_reason = choice.get("finish_reason") or finish_reason
                    if timings := chunk.get("timings"):
                        prompt_tokens = timings.get("prompt_n", prompt_tokens)
                        output_tokens = timings.get("predicted_n", output_tokens)
                        prompt_ms = timings.get("prompt_ms", prompt_ms)
                        output_ms = timings.get("predicted_ms", output_ms)
        except (httpx.HTTPError, RuntimeError) as exc:  # RuntimeError: the client was closed
            raise self._lost(exc, cancel, proc) from exc
        if cancel.is_set():
            raise Cancelled
        return Generation("".join(parts), prompt_tokens, output_tokens,
                          time.monotonic() - started, prompt_ms / 1000, output_ms / 1000,
                          finish_reason)

    def _post(self, body: dict[str, Any], cancel: threading.Event) -> dict[str, Any]:
        proc = self._proc
        try:
            with _cancellable_client(cancel) as client:
                response = client.post(f"{self._url}/v1/chat/completions", json=body)
        except (httpx.HTTPError, RuntimeError) as exc:  # RuntimeError: the client was closed
            raise self._lost(exc, cancel, proc) from exc
        if cancel.is_set():
            raise Cancelled
        if response.status_code != 200:
            raise EngineRefused(response.status_code, response.text)
        reply: dict[str, Any] = response.json()
        return reply

    def _lost(self, exc: Exception, cancel: threading.Event,
              proc: subprocess.Popen[bytes] | None) -> Exception:
        """What a broken connection means: cancelled, the engine died, or neither."""
        if cancel.is_set():
            return Cancelled()
        if proc is not None and proc.poll() is not None:
            self._forget(proc)
            return self._failure("The engine stopped while reading.")
        return EngineError(f"Lost the connection to the engine: {exc}")

    # ---- idle shutdown ------------------------------------------------------------------

    def _set_idle_timer(self, seconds: float | None) -> None:
        """Cancel any pending idle shutdown, then (if `seconds`) schedule a new one."""
        with self._state_lock:
            if self._idle:
                self._idle.cancel()
                self._idle = None
            if seconds is not None:
                self._idle = threading.Timer(seconds, self._on_idle)
                self._idle.daemon = True
                self._idle.start()

    def _on_idle(self) -> None:
        if self._request_lock.acquire(blocking=False):  # busy means it isn't idle
            try:
                log.info("LLM engine idle; unloading the model to free memory")
                self.stop()
            finally:
                self._request_lock.release()


@contextmanager
def _cancellable_client(cancel: threading.Event) -> Iterator[httpx.Client]:
    """An HTTP client that is closed the moment `cancel` is set. Nothing comes back while
    the model reads its input (up to minutes on a processor), so cancelling can't wait for
    the next line or the reply: closing the connection also makes the engine stop."""
    client = httpx.Client(timeout=httpx.Timeout(None, connect=10))
    finished = threading.Event()

    def watch() -> None:
        while not finished.is_set():
            if cancel.wait(0.2):
                client.close()
                return

    threading.Thread(target=watch, name="llm-cancel-watch", daemon=True).start()
    try:
        yield client
    finally:
        finished.set()
        client.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


class _KillOnCloseJob:
    """A Windows job object: processes added to it die when this app's process ends."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.OpenProcess.restype = wintypes.HANDLE
        self._kernel32 = kernel32
        self._handle = kernel32.CreateJobObjectW(None, None)

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in (
                "ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._handle or not kernel32.SetInformationJobObject(
            self._handle, 9, ctypes.byref(info), ctypes.sizeof(info)  # 9 = extended limits
        ):
            log.warning("Could not set up the engine's job object; it may outlive a crash")
            self._handle = None

    def add(self, proc: subprocess.Popen[bytes]) -> None:
        if not self._handle:
            return
        process = self._kernel32.OpenProcess(0x0101, False, proc.pid)  # TERMINATE | SET_QUOTA
        if process:
            self._kernel32.AssignProcessToJobObject(self._handle, process)
            self._kernel32.CloseHandle(process)
