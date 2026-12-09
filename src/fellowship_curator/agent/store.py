"""Agent runs in SQLite: the run's status, its transcript (so it can be resumed), an
audit log of every model call, tool call and approval, and tokens used per day.

Run statuses form a small state machine; a move it doesn't allow is a bug, so it raises:

    running ──────────► awaiting_approval ──► running
       │                     │
       ├─► succeeded         ├─► cancelled / failed
       ├─► failed            └─► interrupted
       ├─► cancelled
       └─► interrupted ──► running (resumed) / cancelled

`interrupted` is set at startup for runs left `running` or `awaiting_approval` by a
crash or a closed app. Their transcripts are saved message by message, so they can be
resumed; replaying an approved create_events is safe because ingest is idempotent.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from fellowship_curator.agent.approval import Approval, ApprovalRequest, Approver
from fellowship_curator.agent.conversation import Conversation
from fellowship_curator.agent.dispatch import ToolOutcome
from fellowship_curator.agent.loops import Outcome, OverBudget, RunObserver, RunResult
from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.types import ChatResult, Message, message_from_dict, message_to_dict


class RunStatus(StrEnum):
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.RUNNING: frozenset({RunStatus.AWAITING_APPROVAL, RunStatus.SUCCEEDED,
                                  RunStatus.FAILED, RunStatus.CANCELLED,
                                  RunStatus.INTERRUPTED}),
    RunStatus.AWAITING_APPROVAL: frozenset({RunStatus.RUNNING, RunStatus.FAILED,
                                            RunStatus.CANCELLED, RunStatus.INTERRUPTED}),
    RunStatus.INTERRUPTED: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
    RunStatus.SUCCEEDED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}

FINAL_STATUS = {Outcome.ANSWERED: RunStatus.SUCCEEDED, Outcome.CANCELLED: RunStatus.CANCELLED}


class InvalidTransition(Exception):
    pass


@dataclass(frozen=True, slots=True)
class RunRecord:
    id: str
    request: str
    attachments: tuple[Path, ...]
    status: RunStatus
    outcome: str | None
    answer: str | None
    error: str | None
    provider: str | None
    model: str | None
    steps: int
    input_tokens: int
    output_tokens: int
    created_at: datetime
    updated_at: datetime

    @property
    def resumable(self) -> bool:
        return self.status is RunStatus.INTERRUPTED


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class RunStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ---- runs ---------------------------------------------------------------------------

    def start(self, request: str, attachments: Sequence[Path] = ()) -> str:
        run_id = uuid.uuid4().hex[:12]
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO agent_runs (id, request, attachments, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, request, json.dumps([str(p) for p in attachments]),
                 RunStatus.RUNNING, now, now))
        return run_id

    def get(self, run_id: str) -> RunRecord:
        row = self._conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return _record(row)

    def recent(self, limit: int = 20) -> list[RunRecord]:
        rows = self._conn.execute(
            "SELECT * FROM agent_runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [_record(r) for r in rows]

    def set_status(self, run_id: str, status: RunStatus, **fields: Any) -> None:
        current = self.get(run_id).status
        if status != current and status not in TRANSITIONS[current]:
            raise InvalidTransition(f"Run {run_id}: {current} -> {status} isn't allowed")
        columns = {"status": str(status), "updated_at": _now(), **fields}
        assignments = ", ".join(f"{name} = ?" for name in columns)
        with self._conn:
            self._conn.execute(f"UPDATE agent_runs SET {assignments} WHERE id = ?",
                               (*columns.values(), run_id))
        if status != current:
            self.audit(run_id, "status", {"from": current, "to": status, **fields})

    def finish(self, run_id: str, result: RunResult) -> None:
        status = FINAL_STATUS.get(result.outcome, RunStatus.FAILED)
        self.set_status(run_id, status, outcome=str(result.outcome), answer=result.answer,
                        error=result.error, steps=result.steps)

    def recover_interrupted(self) -> list[str]:
        """At startup: runs a crash or a closed app left mid-way become `interrupted`."""
        rows = self._conn.execute(
            "SELECT id FROM agent_runs WHERE status IN (?, ?)",
            (RunStatus.RUNNING, RunStatus.AWAITING_APPROVAL)).fetchall()
        ids = [r["id"] for r in rows]
        for run_id in ids:
            self.set_status(run_id, RunStatus.INTERRUPTED)
        return ids

    # ---- transcript ---------------------------------------------------------------------

    def attach(self, run_id: str, convo: Conversation) -> None:
        """Save the transcript so far, then every message as it's added."""
        seq = self._conn.execute(
            "SELECT COUNT(*) FROM agent_messages WHERE run_id = ?", (run_id,)).fetchone()[0]
        for message in convo.messages[seq:]:
            self._save_message(run_id, message)
        convo.listeners.append(lambda message: self._save_message(run_id, message))

    def _save_message(self, run_id: str, message: Message) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO agent_messages (run_id, seq, message_json) VALUES (?, "
                "(SELECT COUNT(*) FROM agent_messages WHERE run_id = ?), ?)",
                (run_id, run_id, json.dumps(message_to_dict(message))))

    def messages(self, run_id: str) -> list[Message]:
        rows = self._conn.execute(
            "SELECT message_json FROM agent_messages WHERE run_id = ? ORDER BY seq",
            (run_id,)).fetchall()
        return [message_from_dict(json.loads(r["message_json"])) for r in rows]

    # ---- audit log ----------------------------------------------------------------------

    def audit(self, run_id: str, kind: str, data: dict[str, Any]) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO agent_audit (run_id, kind, data_json, created_at) VALUES (?,?,?,?)",
                (run_id, kind, json.dumps(data, default=str), _now()))

    def audit_log(self, run_id: str) -> list[tuple[str, dict[str, Any]]]:
        rows = self._conn.execute(
            "SELECT kind, data_json FROM agent_audit WHERE run_id = ? ORDER BY id",
            (run_id,)).fetchall()
        return [(r["kind"], json.loads(r["data_json"])) for r in rows]

    def count_step(self, run_id: str, result: ChatResult) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE agent_runs SET steps = steps + 1, input_tokens = input_tokens + ?,"
                " output_tokens = output_tokens + ?, provider = ?, model = ?, updated_at = ?"
                " WHERE id = ?",
                (result.usage.input_tokens, result.usage.output_tokens, result.provider,
                 result.model, _now(), run_id))

    # ---- tokens -------------------------------------------------------------------------

    def record_usage(self, day: date, input_tokens: int, output_tokens: int) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO agent_token_usage (day, input_tokens, output_tokens, calls)"
                " VALUES (?, ?, ?, 1) ON CONFLICT(day) DO UPDATE SET"
                " input_tokens = input_tokens + excluded.input_tokens,"
                " output_tokens = output_tokens + excluded.output_tokens,"
                " calls = calls + 1",
                (day.isoformat(), input_tokens, output_tokens))

    def tokens_on(self, day: date) -> int:
        row = self._conn.execute(
            "SELECT input_tokens + output_tokens FROM agent_token_usage WHERE day = ?",
            (day.isoformat(),)).fetchone()
        return int(row[0]) if row else 0

    # ---- hooking into a run -------------------------------------------------------------

    def observer(self, run_id: str, today: date, daily_budget: int | None) -> RunObserver:
        return _StoreObserver(self, run_id, today, daily_budget)

    def approver(self, run_id: str, approver: Approver) -> Approver:
        """`approver`, with the run marked awaiting_approval while the person decides."""

        def decide(request: ApprovalRequest) -> Approval:
            self.set_status(run_id, RunStatus.AWAITING_APPROVAL)
            self.audit(run_id, "approval_requested",
                       {"tool": request.tool, "args": request.args.model_dump(mode="json")})
            decision = approver(request)
            self.set_status(run_id, RunStatus.RUNNING)
            approved_args = decision.args or request.args
            self.audit(run_id, "approval_decided", {
                "tool": request.tool, "approved": decision.approved, "note": decision.note,
                "args": approved_args.model_dump(mode="json") if decision.approved else None})
            return decision

        return decide


class _StoreObserver(RunObserver):
    def __init__(self, store: RunStore, run_id: str, today: date,
                 daily_budget: int | None) -> None:
        self.store, self.run_id, self.today, self.budget = store, run_id, today, daily_budget

    def before_model_call(self) -> None:
        if self.budget is not None and self.store.tokens_on(self.today) >= self.budget:
            raise OverBudget(
                f"Today's limit of {self.budget:,} model tokens is used up. Try again tomorrow.")

    def model_called(self, result: ChatResult) -> None:
        usage = result.usage
        self.store.record_usage(self.today, usage.input_tokens, usage.output_tokens)
        self.store.count_step(self.run_id, result)
        self.store.audit(self.run_id, "model_call", {
            "provider": result.provider, "model": result.model,
            "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
            "latency_s": round(result.latency_s, 3), "stop_reason": result.stop_reason,
            "tool_calls": [c.name for c in result.message.tool_calls]})

    def model_failed(self, error: ProviderError) -> None:
        self.store.audit(self.run_id, "model_error",
                         {"error": str(error), "retryable": error.retryable})

    def tool_ran(self, outcome: ToolOutcome) -> None:
        self.store.audit(self.run_id, "tool_call", {
            "tool": outcome.call.name, "arguments": outcome.call.arguments,
            "status": outcome.status, "approval": outcome.approval,
            "attempts": outcome.attempts, "duration_s": round(outcome.duration_s, 3)})


def _record(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        id=row["id"], request=row["request"],
        attachments=tuple(Path(p) for p in json.loads(row["attachments"])),
        status=RunStatus(row["status"]), outcome=row["outcome"], answer=row["answer"],
        error=row["error"], provider=row["provider"], model=row["model"], steps=row["steps"],
        input_tokens=row["input_tokens"], output_tokens=row["output_tokens"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )
