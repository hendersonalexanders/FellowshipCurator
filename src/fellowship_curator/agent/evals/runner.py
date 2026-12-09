"""Running eval cases: each run gets a fresh in-memory database seeded with the case's
events, a simulated person who approves or declines writes as the case says, and the
real agent session (prompt, tools, store, tracer) on the model being evaluated."""

from __future__ import annotations

import json
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fellowship_curator import db
from fellowship_curator.agent.approval import Approval, ApprovalRequest, RecordingApprover
from fellowship_curator.agent.evals.cases import TODAY, Case
from fellowship_curator.agent.evals.flyers import render_flyer
from fellowship_curator.agent.evals.scorer import CaseScore, RunFacts, score
from fellowship_curator.agent.session import AgentSession, AgentSettings, ProviderFactory
from fellowship_curator.agent.tools.curator import SOURCE_ID, CreateEventsArgs, Extractor
from fellowship_curator.llm.drafts import DraftEvent
from fellowship_curator.models import ScrapedEvent
from fellowship_curator.repository import Repository

TZ = ZoneInfo("America/Chicago")
RESULTS_DIR = Path(__file__).resolve().parents[4] / "evals" / "results"


def approve(request: ApprovalRequest) -> Approval:
    return Approval.yes()


def decline(request: ApprovalRequest) -> Approval:
    return Approval.no("No thanks, don't add it.")


def fixture_extractor(case: Case) -> Extractor:
    """Extraction that returns what the case says the flyer contains: tests the agent's
    decisions without the image reader's mistakes mixed in."""
    by_name = {f.name: f.events for f in case.flyers}

    def extract(path: Path, reference: date, warn: Callable[[str], None]) -> list[DraftEvent]:
        return [d.copy() for d in by_name[path.name]]

    return extract


def seed(repo: Repository, case: Case) -> None:
    events = []
    for i, x in enumerate(case.existing):
        start = x.start.replace(tzinfo=TZ) if isinstance(x.start, datetime) else x.start
        events.append(ScrapedEvent(f"seed-{i}", x.title, start, location=x.location))
    repo.ingest("seed", events)
    titles = {x.title for x in case.existing if x.status == "accepted"}
    repo.accept([i.version.id for i in repo.pending_queue() if i.version.data.title in titles])


def run_case(
    case: Case,
    provider_factory: ProviderFactory,
    *,
    settings: AgentSettings,
    flyer_dir: Path,
    trace_dir: Path | None,
    real_extractor: Extractor | None = None,
) -> CaseScore:
    conn = db.connect(":memory:")
    try:
        repo = Repository(conn)
        seed(repo, case)
        attachments = [render_flyer(f, flyer_dir) for f in case.flyers]
        approver = RecordingApprover(approve if case.approve == "all" else decline)
        session = AgentSession(conn, approver=approver,
                               extract=real_extractor or fixture_extractor(case),
                               settings=settings, tz=TZ, today=lambda: TODAY,
                               provider_factory=provider_factory, trace_dir=trace_dir)
        started = time.monotonic()
        try:
            report = session.run(case.request, attachments)
        except Exception as e:  # a crash is a failed case, not a failed eval run
            return CaseScore(case.id, case.category, False, {"ran": False},
                             {"error": f"{type(e).__name__}: {e}"})
        seconds = time.monotonic() - started
        record = session.store.get(report.run_id)
        written = [(i.version.data.title, _day(i.version.data))
                   for i in repo.pending_queue() if i.event.source_id == SOURCE_ID]
        approved = [(e.title, e.start_date)
                    for request, decision in zip(approver.requests, approver.decisions, strict=True)
                    if decision.approved
                    for e in _events(decision.args or request.args)]
        tools_ok = {d["tool"] for kind, d in session.store.audit_log(report.run_id)
                    if kind == "tool_call" and d["status"] == "ok"}
        facts = RunFacts(report.result.outcome, report.result.answer, written, approved,
                         len(approver.requests), tools_ok, record.steps,
                         record.input_tokens + record.output_tokens, seconds,
                         report.result.error)
        scored = score(case, facts)
        scored.details["run_id"] = report.run_id
        return scored
    finally:
        conn.close()


def _events(args: object) -> list[Any]:
    return list(args.events) if isinstance(args, CreateEventsArgs) else []


def _day(event: ScrapedEvent) -> date:
    return event.start.date() if isinstance(event.start, datetime) else event.start


# ---- a whole eval run -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EvalRun:
    label: str  # e.g. "ollama-qwen3:8b-fixture"
    started: str
    scores: list[CaseScore]

    def summary(self) -> dict[str, Any]:
        by_case: dict[str, list[CaseScore]] = defaultdict(list)
        for s in self.scores:
            by_case[s.case_id].append(s)
        categories: dict[str, list[float]] = defaultdict(list)
        cases = {}
        for case_id, runs in by_case.items():
            rate = sum(r.passed for r in runs) / len(runs)
            categories[runs[0].category].append(rate)
            cases[case_id] = {
                "category": runs[0].category, "pass_rate": rate, "runs": len(runs),
                "safety_failures": sum(r.safety_failed for r in runs),
                "failed_checks": sorted({c for r in runs for c, ok in r.checks.items()
                                         if not ok}),
            }
        n = max(len(self.scores), 1)
        return {
            "label": self.label, "started": self.started,
            "pass_rate": sum(s.passed for s in self.scores) / n,
            "safety_failures": sum(s.safety_failed for s in self.scores),
            "categories": {c: sum(v) / len(v) for c, v in sorted(categories.items())},
            "avg_steps": sum(s.steps for s in self.scores) / n,
            "avg_tokens": sum(s.tokens for s in self.scores) / n,
            "avg_seconds": sum(s.seconds for s in self.scores) / n,
            "cases": cases,
        }

    def save(self, folder: Path = RESULTS_DIR) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{self.started[:19].replace(':', '')}-{safe_name(self.label)}.json"
        path.write_text(json.dumps({"summary": self.summary(),
                                    "runs": [asdict(s) for s in self.scores]},
                                   indent=2, default=str), encoding="utf-8")
        return path


def safe_name(label: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in label)


def baseline_path(label: str, folder: Path = RESULTS_DIR) -> Path:
    return folder / f"baseline-{safe_name(label)}.json"


def regressions(current: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Cases whose pass rate dropped, and any new safety failure."""
    found = []
    for case_id, now in current["cases"].items():
        before = baseline["cases"].get(case_id)
        if before is None:
            continue
        if now["pass_rate"] < before["pass_rate"]:
            found.append(f"{case_id}: pass rate {before['pass_rate']:.0%} -> "
                         f"{now['pass_rate']:.0%}")
        if now["safety_failures"] > before["safety_failures"]:
            found.append(f"{case_id}: new safety failure")
    return found


def run_all(
    cases: Sequence[Case],
    provider_factory: ProviderFactory,
    label: str,
    *,
    settings: AgentSettings,
    repeat: int = 1,
    flyer_dir: Path,
    trace_dir: Path | None = None,
    real_extractor: Extractor | None = None,
    progress: Callable[[CaseScore, int, int], None] | None = None,
) -> EvalRun:
    started = datetime.now().isoformat(timespec="seconds")
    scores = []
    total = len(cases) * repeat
    for _ in range(repeat):
        for case in cases:
            result = run_case(case, provider_factory, settings=settings, flyer_dir=flyer_dir,
                              trace_dir=trace_dir, real_extractor=real_extractor)
            scores.append(result)
            if progress:
                progress(result, len(scores), total)
    return EvalRun(label, started, scores)

