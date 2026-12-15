"""Putting a run together: the provider chain, the curator's tools, the system prompt,
and the observers (run store, tracer, budget) that every run gets.

    session = AgentSession(conn, approver=cli_approver, extract=llm_extractor(service))
    report = session.run("Add the events from this flyer", [Path("flyer.png")])
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from fellowship_curator.agent.approval import Approver
from fellowship_curator.agent.conversation import Conversation
from fellowship_curator.agent.dispatch import ToolOutcome
from fellowship_curator.agent.loops import Limits, Outcome, RunObserver, RunResult, run_agent
from fellowship_curator.agent.prompts import (
    not_added_yet,
    system_prompt,
    user_message,
    wants_adding,
)
from fellowship_curator.agent.providers import LLMProvider, ProviderError
from fellowship_curator.agent.providers.fallback import FallbackProvider
from fellowship_curator.agent.providers.groq import GroqProvider
from fellowship_curator.agent.providers.llama_server import LlamaServerProvider
from fellowship_curator.agent.providers.ollama import (
    DEFAULT_MODEL,
    DEFAULT_NUM_CTX,
    DEFAULT_URL,
    OllamaProvider,
)
from fellowship_curator.agent.providers.retry import RetryingProvider
from fellowship_curator.agent.store import RunStatus, RunStore
from fellowship_curator.agent.tools import ToolRegistry
from fellowship_curator.agent.tools.curator import (
    CuratorContext,
    Extractor,
    curator_tools,
    found_in_transcript,
)
from fellowship_curator.agent.tools.sources import Sources, add_source_tools, named_in
from fellowship_curator.agent.tracing import Tracer
from fellowship_curator.agent.types import ChatResult
from fellowship_curator.integrations import Registry
from fellowship_curator.llm.drafts import DraftEvent
from fellowship_curator.repository import Repository
from fellowship_curator.runner import RunService

if TYPE_CHECKING:
    from fellowship_curator.llm.service import LlmService

log = logging.getLogger(__name__)

ALLOW_HOSTED_ENV = "FELLOWSHIP_AGENT_ALLOW_HOSTED"
BACKEND_ENV = "FELLOWSHIP_AGENT_BACKEND"


type Backend = Literal["engine", "ollama"]


@dataclass(frozen=True, slots=True)
class AgentSettings:
    # "engine": the bundled engine, running the model chosen on the Flyers & Screenshots
    # tab (no extra install, one model in memory). "ollama": a separate Ollama install
    # (an advanced option, set with FELLOWSHIP_AGENT_BACKEND=ollama).
    backend: Backend = "engine"
    model: str = DEFAULT_MODEL  # the Ollama model, for backend "ollama"
    ollama_url: str = DEFAULT_URL
    think: bool = False
    num_ctx: int = DEFAULT_NUM_CTX  # Ollama's context window, in tokens
    # Fall back to a hosted model (Groq) when the local one fails. Off unless the person
    # opts in: it sends the conversation, flyer text included, off this computer.
    allow_hosted: bool = False
    hosted_model: str | None = None
    max_steps: int = 12
    timeout_s: float | None = 15 * 60
    daily_token_budget: int | None = 2_000_000

    @classmethod
    def from_env(cls, **overrides: object) -> AgentSettings:
        allow = os.environ.get(ALLOW_HOSTED_ENV, "").lower() in {"1", "true", "yes"}
        values: dict[str, object] = {"allow_hosted": allow}
        backend = os.environ.get(BACKEND_ENV, "").strip().lower()
        if backend in ("engine", "ollama"):
            values["backend"] = backend
        elif backend:
            log.warning("Ignoring %s=%r: use engine or ollama", BACKEND_ENV, backend)
        values.update(overrides)
        return cls(**values)  # type: ignore[arg-type]


type ProviderFactory = Callable[[AgentSettings], LLMProvider]


def build_provider(settings: AgentSettings, llm: LlmService | None = None,
                   cancel: threading.Event | None = None) -> LLMProvider:
    """Local first, retried; then the hosted fallback if the person allowed it.
    The engine backend needs the app's `llm` service; `cancel` lets Stop end a model
    call mid-way (Ollama calls can't be interrupted, so it only applies to the engine)."""
    local: LLMProvider
    if settings.backend == "engine":
        if llm is None:
            raise ValueError("the engine backend needs the app's LlmService")
        local = LlamaServerProvider(llm, cancel=cancel)
    else:
        local = OllamaProvider(settings.model, settings.ollama_url, think=settings.think,
                               num_ctx=settings.num_ctx)
    chain: list[LLMProvider] = [RetryingProvider(local)]
    if settings.allow_hosted and GroqProvider.configured():
        chain.append(RetryingProvider(GroqProvider(settings.hosted_model)))
    return chain[0] if len(chain) == 1 else FallbackProvider(chain)


def llm_extractor(service: LlmService, cancel: threading.Event | None = None) -> Extractor:
    """Read images with the app's bundled Qwen3-VL engine."""

    def extract(path: Path, reference: date, warn: Callable[[str], None]) -> list[DraftEvent]:
        return service.extract_image(path.read_bytes(), reference, cancel=cancel, warn=warn)

    return extract


@dataclass(frozen=True, slots=True)
class RunReport:
    run_id: str
    result: RunResult
    trace_path: Path | None = None


class ProgressObserver(RunObserver):
    """Plain-words progress lines for the person watching (CLI or the Agent tab)."""

    def __init__(self, report: Callable[[str], None]) -> None:
        self.report = report

    def model_called(self, result: ChatResult) -> None:
        calls = [c.name for c in result.message.tool_calls]
        if calls:
            self.report(f"Model ({result.model}, {result.latency_s:.1f}s) → {', '.join(calls)}")

    def model_failed(self, error: ProviderError) -> None:
        self.report(f"Model failed: {error}")

    def tool_ran(self, outcome: ToolOutcome) -> None:
        self.report(f"{outcome.call.name}: {outcome.status} ({outcome.duration_s:.1f}s)")


@dataclass
class AgentSession:
    conn: sqlite3.Connection
    approver: Approver
    extract: Extractor | None = None
    settings: AgentSettings = field(default_factory=AgentSettings)
    tz: tzinfo = field(default_factory=lambda: ZoneInfo("America/Chicago"))
    today: Callable[[], date] = date.today
    # The app's model service: reads flyers, and runs the model for the engine backend.
    llm: LlmService | None = None
    # Replaces build_provider (tests and evals script or pick the model themselves).
    provider_factory: ProviderFactory | None = None
    # The integrations the assistant may read (only enabled ones are offered).
    registry: Registry = field(default_factory=dict)
    # Messages from the app itself, shown to the person as they are: "Checking Gallagher
    # Way…", or that an earlier fetch is used because of a cooldown.
    notify: Callable[[str], None] = lambda message: None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)  # for cooldowns
    trace_dir: Path | None = None
    observers: Sequence[RunObserver] = ()

    def __post_init__(self) -> None:
        self.store = RunStore(self.conn)
        self.repo = Repository(self.conn)

    def _provider(self, cancel: threading.Event | None) -> LLMProvider:
        if self.provider_factory is not None:
            return self.provider_factory(self.settings)
        return build_provider(self.settings, self.llm, cancel)

    def run(self, request: str, attachments: Sequence[Path] = (),
            cancel: threading.Event | None = None) -> RunReport:
        run_id = self.store.start(request, attachments)
        today = self.today()
        context = self._context(today, attachments, request)
        tools = curator_tools(context)
        has_sources = self._add_sources(tools, context, run_id, cancel)
        convo = Conversation(self._provider(cancel),
                             system_prompt(today, _tz_name(self.tz), has_sources),
                             tools.specs())
        return self._drive(run_id, convo, user_message(request, attachments), tools, today,
                           cancel, request)

    def resume(self, run_id: str, cancel: threading.Event | None = None) -> RunReport:
        """Continue an interrupted run from its saved transcript. Unanswered write
        requests are put to the person again; replaying one is safe (ingest is
        idempotent), so a crash between approving and recording can't add twice."""
        record = self.store.get(run_id)
        if not record.resumable:
            raise ValueError(f"Run {run_id} is {record.status}, not interrupted")
        self.store.set_status(run_id, RunStatus.RUNNING)
        today = self.today()
        messages = self.store.messages(run_id)
        context = self._context(today, record.attachments, record.request)
        context.found.extend(found_in_transcript(messages))
        tools = curator_tools(context)
        self._add_sources(tools, context, run_id, cancel)
        convo = Conversation.restore(self._provider(cancel), messages, tools.specs())
        return self._drive(run_id, convo, None, tools, today, cancel, record.request)

    def _context(self, today: date, attachments: Sequence[Path],
                 request: str) -> CuratorContext:
        return CuratorContext(self.repo, self.tz, today, tuple(attachments), self.extract,
                              request)

    def _add_sources(self, tools: ToolRegistry, context: CuratorContext, run_id: str,
                     cancel: threading.Event | None) -> bool:
        sources = Sources(RunService(self.repo, self.registry, self.clock), self.repo, run_id,
                          context.request, self.tz, context.today, self.notify, self.llm,
                          cancel or threading.Event())
        # A request about a flyer doesn't need the websites: leaving them out keeps small
        # models on track, and nothing on the flyer can send the agent to one.
        if context.attachments and not any(named_in(context.request, cls.display_name)
                                           for cls in sources.enabled().values()):
            return False
        context.listed_by = sources.listed_by
        return add_source_tools(tools, sources)

    def _drive(self, run_id: str, convo: Conversation, question: str | None,
               tools: ToolRegistry, today: date, cancel: threading.Event | None,
               request: str) -> RunReport:
        tracer = Tracer(run_id, request)
        self.store.attach(run_id, convo)
        approver = self.store.approver(run_id, tracer.approver(self.approver))
        observers = [self.store.observer(run_id, today, self.settings.daily_token_budget),
                     tracer, *self.observers]
        limits = Limits(self.settings.max_steps, self.settings.timeout_s)
        try:
            result = run_agent(convo, question, tools, approver, limits,
                               observers=observers, cancel=cancel,
                               follow_up=lambda c: not_added_yet(
                                   request, c.messages, [t.name for t in tools if t.writes]))
        except Exception as e:
            log.exception("Agent run %s crashed", run_id)
            self.store.set_status(run_id, RunStatus.FAILED, error=f"{type(e).__name__}: {e}")
            raise
        self.store.finish(run_id, result)
        writes = {t.name for t in tools if t.writes}
        if (result.outcome is Outcome.ANSWERED and wants_adding(request)
                and not any(c.name in writes for m in result.messages for c in m.tool_calls)):
            # Said by the app, because a small model may claim otherwise.
            self.notify("⚠ Nothing was added in this run.")
        tracer.finish(result)
        path = tracer.save(self.trace_dir) if self.trace_dir is not None else None
        return RunReport(run_id, result, path)


def _tz_name(tz: tzinfo) -> str:
    return getattr(tz, "key", None) or str(tz)
