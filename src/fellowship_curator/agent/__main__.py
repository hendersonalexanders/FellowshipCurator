"""The curator agent from the command line.

    python -m fellowship_curator.agent run "Add the events from this flyer" --image flyer.png
    python -m fellowship_curator.agent runs
    python -m fellowship_curator.agent trace <run id>
    python -m fellowship_curator.agent resume <run id>

Uses the app's own database unless --db says otherwise; writes still need a "y" at the
prompt and only ever reach the Review Queue.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from fellowship_curator import db, paths
from fellowship_curator.agent.approval import cli_approver
from fellowship_curator.agent.session import AgentSession, AgentSettings, ProgressObserver
from fellowship_curator.agent.store import RunStore
from fellowship_curator.agent.tools.curator import Extractor
from fellowship_curator.agent.tracing import format_trace, load_trace
from fellowship_curator.integrations import discover

if TYPE_CHECKING:
    from fellowship_curator.llm.service import LlmService


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # a cp1252 console mustn't crash on dashes or dots
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(prog="python -m fellowship_curator.agent")
    parser.add_argument("--db", type=Path, default=None, help="database (default: the app's)")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="ask the agent to do something")
    run.add_argument("request")
    run.add_argument("--image", type=Path, action="append", default=[],
                     help="attach an image (repeatable)")
    run.add_argument("--ollama", action="store_true",
                     help="run on Ollama instead of the bundled engine")
    run.add_argument("--model", default=None, help="Ollama model (default qwen3:8b)")
    run.add_argument("--allow-hosted", action="store_true",
                     help="fall back to Groq (GROQ_API_KEY) if the local model fails")
    commands.add_parser("runs", help="list recent runs")
    trace = commands.add_parser("trace", help="show a run's trace")
    trace.add_argument("run_id")
    resume = commands.add_parser("resume", help="continue an interrupted run")
    resume.add_argument("run_id")
    args = parser.parse_args(argv)

    if args.command == "trace":
        path = paths.agent_traces_dir() / f"{args.run_id}.json"
        if not path.exists():
            print(f"No trace for run {args.run_id}", file=sys.stderr)
            return 1
        print(format_trace(load_trace(path)))
        return 0

    conn = db.connect(args.db or paths.db_path())
    try:
        if args.command == "runs":
            for record in RunStore(conn).recent():
                print(f"{record.id}  {record.created_at:%Y-%m-%d %H:%M}  {record.status:<17} "
                      f"{record.steps} steps  {record.request[:60]}")
            return 0
        return _run(conn, args)
    finally:
        conn.close()


def _run(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    from fellowship_curator.llm.service import LlmService

    overrides: dict[str, object] = {}
    if getattr(args, "ollama", False) or getattr(args, "model", None):
        overrides["backend"] = "ollama"
    if getattr(args, "model", None):
        overrides["model"] = args.model
    if getattr(args, "allow_hosted", False):
        overrides["allow_hosted"] = True
    service = LlmService.for_app()
    session = AgentSession(conn, approver=cli_approver, extract=_extractor(service),
                           llm=service, settings=AgentSettings.from_env(**overrides),
                           registry=discover(), notify=lambda line: print(f"  {line}"),
                           tz=_local_zone(), trace_dir=paths.agent_traces_dir(),
                           observers=[ProgressObserver(lambda line: print(f"  · {line}"))])
    if args.command == "resume":
        report = session.resume(args.run_id)
    else:
        missing = [p for p in args.image if not p.is_file()]
        if missing:
            print(f"Not found: {', '.join(map(str, missing))}", file=sys.stderr)
            return 1
        report = session.run(args.request, [p.resolve() for p in args.image])
    result = report.result
    print()
    print(result.answer if result.answer is not None else f"[{result.outcome}] {result.error}")
    print(f"\n(run {report.run_id}: {result.outcome}, {result.steps} steps; "
          f"`python -m fellowship_curator.agent trace {report.run_id}` for details)")
    return 0 if result.answer is not None else 2


def _extractor(service: LlmService) -> Extractor | None:
    from fellowship_curator.agent.session import llm_extractor

    if not service.ready:
        print(f"(Image reading is unavailable: {service.unavailable_reason()})", file=sys.stderr)
        return None
    return llm_extractor(service)


def _local_zone() -> ZoneInfo:
    from fellowship_curator.ui.llm_view import local_zone

    return local_zone()


if __name__ == "__main__":
    raise SystemExit(main())
