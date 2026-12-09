"""The app's bundled llama.cpp engine (`llama-server`) as an agent provider.

It runs whichever Qwen3-VL model the LLM Parsing tab set up, through the same engine
that reads flyers. That has three effects:
- nothing extra to install (no Ollama);
- the model picker, hardware recommendation and speed check on that tab choose the
  agent's model too;
- reading a flyer mid-run (`extract_events`) reuses the loaded model, so a machine with
  one modest graphics card never holds two models at once.

The engine speaks the OpenAI format (openai_wire.py); its chat template turns tool
definitions and calls into the model's own tool-calling format.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING

from fellowship_curator.agent.providers.base import ProviderError, check_fits, check_inputs
from fellowship_curator.agent.providers.openai_wire import request_body, result_from_wire
from fellowship_curator.agent.types import ChatResult, Message, ToolSpec
from fellowship_curator.llm.engine import (
    CONTEXT,
    Cancelled,
    EngineConfig,
    EngineError,
    EngineRefused,
    OutOfMemory,
)

if TYPE_CHECKING:
    from fellowship_curator.llm.catalog import ModelSpec
    from fellowship_curator.llm.service import LlmService


class LlamaServerProvider:
    name = "engine"

    def __init__(self, service: LlmService, *, model: ModelSpec | None = None,
                 cancel: threading.Event | None = None) -> None:
        """`model` overrides the LLM Parsing tab's choice (evals use it). `cancel` stops a
        model call mid-way; the run loop then reports the run as cancelled."""
        self._service = service
        self._model = model
        self._cancel = cancel

    @property
    def model(self) -> str:
        if self._model is not None:
            return self._model.id
        spec = self._service.settings().model
        return spec.id if spec else "none"

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> ChatResult:
        check_inputs(messages, tools)
        config = self._config()
        body = request_body(messages, tools)
        check_fits(body, CONTEXT, config.model.display_name)
        assert self._service.engine is not None  # config() checked it
        stop = self._cancel or self._service.default_cancel or threading.Event()

        started = time.perf_counter()
        try:
            data = self._service.engine.complete(config, body, stop)
        except Cancelled as e:
            raise ProviderError("Stopped.") from e
        except OutOfMemory as e:
            raise ProviderError(str(e)) from e
        except EngineRefused as e:
            if e.status == 400 and "context" in e.detail.lower():
                raise ProviderError(
                    f"The conversation is too long for {config.model.display_name}.") from e
            raise ProviderError(str(e), retryable=e.status >= 500) from e
        except EngineError as e:  # the engine crashed or the connection dropped
            raise ProviderError(str(e), retryable=True) from e
        return result_from_wire(data, self.name, config.model.id,
                                time.perf_counter() - started)

    def _config(self) -> EngineConfig:
        from fellowship_curator.llm.service import LlmUnavailable

        try:
            return self._service.config(model=self._model)
        except LlmUnavailable as e:
            raise ProviderError(str(e)) from e
