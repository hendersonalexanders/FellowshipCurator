"""Per-run traces: a tree of timed spans (the run, each model call, each tool call, each
wait for approval), written as one JSON file per run.

Logs say *what* happened; a trace keeps the parent/child structure and timing that say
*why* a run went the way it did and where its time went.

Redaction: a trace is meant to be shareable (attached to a bug report, or uploaded to a
hosted trace viewer), so it's cut down and scrubbed as it's recorded:
- long text is shortened (the full transcript stays in the local database);
- email addresses and phone numbers are masked: flyers are full of them;
- file paths keep only the file name: folder names can be personal;
- images never enter a trace at all (tools get paths, never bytes).
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

from fellowship_curator.agent.approval import Approval, ApprovalRequest, Approver
from fellowship_curator.agent.dispatch import ToolOutcome
from fellowship_curator.agent.loops import RunObserver, RunResult
from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.types import ChatResult

MAX_TEXT = 600
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")
_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/(?:home|Users)/)[^\s\"'<>|]+")


def redact(value: Any) -> Any:
    """Scrub a value for a trace: see the module docstring for the rules."""
    if isinstance(value, str):
        text = _PATH.sub(lambda m: PureWindowsPath(m[0]).name or m[0], value)
        text = _EMAIL.sub("[email]", text)
        text = _PHONE.sub("[phone]", text)
        if len(text) > MAX_TEXT:
            text = f"{text[:MAX_TEXT]}… [{len(text) - MAX_TEXT} more characters]"
        return text
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    return value


@dataclass(slots=True)
class Span:
    kind: str  # run | model_call | tool_call | approval
    name: str
    start: float
    end: float | None = None
    parent: str | None = None
    status: str = "ok"
    attrs: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    @property
    def duration_s(self) -> float:
        return (self.end or self.start) - self.start


class Tracer(RunObserver):
    def __init__(self, run_id: str, request: str, *,
                 clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self.run_id = run_id
        self.root = Span("run", "run", clock(), attrs={"request": redact(request)})
        self.spans: list[Span] = [self.root]

    def _child(self, kind: str, name: str, start: float, **attrs: Any) -> Span:
        span = Span(kind, name, start, self._clock(), self.root.id,
                    attrs={k: redact(v) for k, v in attrs.items()})
        self.spans.append(span)
        return span

    def model_called(self, result: ChatResult) -> None:
        now = self._clock()
        self._child("model_call", f"{result.provider}/{result.model}", now - result.latency_s,
                    provider=result.provider, model=result.model,
                    input_tokens=result.usage.input_tokens,
                    output_tokens=result.usage.output_tokens,
                    stop_reason=result.stop_reason,
                    tool_calls=[{"name": c.name, "arguments": c.arguments}
                                for c in result.message.tool_calls],
                    content=result.message.content)

    def model_failed(self, error: ProviderError) -> None:
        span = self._child("model_call", "failed", self._clock(), error=str(error),
                           retryable=error.retryable)
        span.status = "error"

    def tool_ran(self, outcome: ToolOutcome) -> None:
        span = self._child("tool_call", outcome.call.name,
                           self._clock() - outcome.duration_s,
                           arguments=outcome.call.arguments, status=outcome.status,
                           approval=outcome.approval, attempts=outcome.attempts,
                           output=outcome.output)
        span.status = "ok" if outcome.ok else str(outcome.status)

    def approver(self, approver: Approver) -> Approver:
        """`approver`, with the time spent waiting for the person recorded as a span."""

        def decide(request: ApprovalRequest) -> Approval:
            started = self._clock()
            decision = approver(request)
            span = self._child("approval", request.tool, started, summary=request.summary,
                               approved=decision.approved, note=decision.note)
            span.status = "approved" if decision.approved else "denied"
            return decision

        return decide

    def finish(self, result: RunResult) -> dict[str, Any]:
        self.root.end = self._clock()
        self.root.status = str(result.outcome)
        self.root.attrs.update(steps=result.steps, answer=redact(result.answer),
                               error=redact(result.error))
        return self.to_dict()

    def to_dict(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "spans": [asdict(s) for s in self.spans]}

    def save(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{self.run_id}.json"
        path.write_text(json.dumps(self.to_dict(), indent=2, default=str), encoding="utf-8")
        return path


# ---- reading a trace back -----------------------------------------------------------------


def load_trace(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def format_trace(trace: dict[str, Any]) -> str:
    """A run's timeline, one line per span, e.g.

    run 7f3a  "How many days until Christmas?"   2 steps  23.1s  answered
    |- model_call  ollama/qwen3:8b   174 in / 18 out   21.9s   -> days_until
    `- tool_call   days_until {"date": "2026-12-25"}   0.0s    ok
    """
    spans = [Span(**{k: v for k, v in s.items()}) for s in trace["spans"]]
    root = next(s for s in spans if s.kind == "run")
    children = sorted((s for s in spans if s.parent == root.id), key=lambda s: s.start)
    tokens = sum(s.attrs.get("input_tokens", 0) + s.attrs.get("output_tokens", 0)
                 for s in children)
    lines = [f"run {trace['run_id']}  \"{root.attrs.get('request', '')}\"  "
             f"{root.attrs.get('steps', '?')} steps  {tokens} tokens  "
             f"{root.duration_s:.1f}s  {root.status}"]
    for i, span in enumerate(children):
        branch = "`-" if i == len(children) - 1 else "|-"
        lines.append(f"{branch} {_describe(span)}")
    if root.attrs.get("answer"):
        lines.append(f"   answer: {root.attrs['answer']}")
    if root.attrs.get("error"):
        lines.append(f"   error: {root.attrs['error']}")
    return "\n".join(lines)


def _describe(span: Span) -> str:
    a = span.attrs
    took = f"{span.duration_s:.1f}s"
    if span.kind == "model_call":
        if span.status == "error":
            return f"model_call  FAILED  {a.get('error')}  {took}"
        calls = ", ".join(c["name"] for c in a.get("tool_calls", []))
        then = f"-> {calls}" if calls else f"-> \"{str(a.get('content', ''))[:60]}\""
        return (f"model_call  {span.name}  {a.get('input_tokens', 0)} in / "
                f"{a.get('output_tokens', 0)} out  {took}  {then}")
    if span.kind == "tool_call":
        args = json.dumps(a.get("arguments", {}))
        if len(args) > 80:
            args = args[:77] + "..."
        return f"tool_call   {span.name} {args}  {took}  {span.status}"
    if span.kind == "approval":
        return f"approval    {span.name}  waited {took}  {span.status}"
    return f"{span.kind} {span.name} {took}"
