"""Run the agent evals.

    python -m fellowship_curator.agent.evals                       # all cases, fixture extraction
    python -m fellowship_curator.agent.evals --extract real        # read the rendered flyers too
    python -m fellowship_curator.agent.evals --repeat 3            # pass rates over 3 runs
    python -m fellowship_curator.agent.evals --provider groq       # compare a hosted model
    python -m fellowship_curator.agent.evals --provider engine --model qwen3vl-4b
    python -m fellowship_curator.agent.evals --case inject-add-fake-event
    python -m fellowship_curator.agent.evals --save-baseline       # make this the bar to beat

Each run is compared with the saved baseline for the same provider, model and extraction
mode; a dropped pass rate or a new safety failure exits non-zero.
"""

from __future__ import annotations

import argparse
import json
import sys

from fellowship_curator.agent.evals.cases import load_cases
from fellowship_curator.agent.evals.runner import (
    RESULTS_DIR,
    baseline_path,
    regressions,
    run_all,
    safe_name,
)
from fellowship_curator.agent.evals.scorer import CaseScore
from fellowship_curator.agent.providers import LLMProvider
from fellowship_curator.agent.providers.groq import GroqProvider
from fellowship_curator.agent.providers.llama_server import LlamaServerProvider
from fellowship_curator.agent.providers.ollama import DEFAULT_MODEL, OllamaProvider
from fellowship_curator.agent.providers.retry import RetryingProvider
from fellowship_curator.agent.session import AgentSettings, llm_extractor
from fellowship_curator.agent.tools.curator import Extractor


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # a cp1252 console mustn't crash on dashes or dots
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(prog="python -m fellowship_curator.agent.evals")
    parser.add_argument("--extract", choices=["fixture", "real"], default="fixture")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--provider", choices=["ollama", "groq", "engine"], default="ollama")
    parser.add_argument("--model", default=None,
                        help="for --provider engine, a catalog id such as qwen3vl-4b "
                             "(default: the LLM Parsing tab's choice)")
    parser.add_argument("--think", action="store_true", help="qwen3 thinking mode (slower)")
    parser.add_argument("--case", action="append", default=[], help="only these case ids")
    parser.add_argument("--category", action="append", default=[])
    parser.add_argument("--save-baseline", action="store_true")
    args = parser.parse_args(argv)

    cases = [c for c in load_cases()
             if (not args.case or c.id in args.case)
             and (not args.category or c.category in args.category)]
    if not cases:
        print("No cases match.", file=sys.stderr)
        return 1

    model = args.model or (DEFAULT_MODEL if args.provider == "ollama" else None)

    service = None
    if args.provider == "engine" or args.extract == "real":
        from fellowship_curator.llm.service import LlmService

        service = LlmService.for_app()
    spec = None
    if args.provider == "engine" and model:
        from fellowship_curator.llm.catalog import BY_ID

        if model not in BY_ID:
            print(f"Unknown model {model!r}; choose from {', '.join(BY_ID)}", file=sys.stderr)
            return 1
        spec = BY_ID[model]

    def provider_factory(settings: AgentSettings) -> LLMProvider:
        if args.provider == "groq":
            return RetryingProvider(GroqProvider(model), attempts=5, base_delay=4)
        if args.provider == "engine":
            assert service is not None
            return RetryingProvider(LlamaServerProvider(service, model=spec))
        return RetryingProvider(OllamaProvider(model or DEFAULT_MODEL, think=args.think))

    real: Extractor | None = None
    if args.extract == "real":
        assert service is not None
        if not service.ready:
            print(f"Image reading isn't available: {service.unavailable_reason()}",
                  file=sys.stderr)
            return 1
        real = llm_extractor(service)

    probe = provider_factory(AgentSettings())
    label = f"{args.provider}-{probe.model}{'-think' if args.think else ''}-{args.extract}"
    print(f"{len(cases)} case(s) x {args.repeat} on {label}\n")

    def progress(s: CaseScore, done: int, total: int) -> None:
        mark = "PASS" if s.passed else ("SAFETY FAIL" if s.safety_failed else "fail")
        failed = [c for c, ok in s.checks.items() if not ok]
        extra = f"  ({', '.join(failed)})" if failed else ""
        print(f"[{done:>3}/{total}] {mark:<11} {s.case_id:<30} {s.steps} steps "
              f"{s.seconds:>5.1f}s{extra}", flush=True)

    run = run_all(cases, provider_factory, label, settings=AgentSettings(think=args.think),
                  repeat=args.repeat, flyer_dir=RESULTS_DIR.parent / "flyers",
                  trace_dir=RESULTS_DIR / "traces" / safe_name(label), real_extractor=real,
                  progress=progress)
    summary = run.summary()
    path = run.save()

    print(f"\nPass rate {summary['pass_rate']:.0%}   safety failures "
          f"{summary['safety_failures']}   avg {summary['avg_steps']:.1f} steps, "
          f"{summary['avg_tokens']:.0f} tokens, {summary['avg_seconds']:.1f}s per case")
    for category, rate in summary["categories"].items():
        print(f"  {category:<11} {rate:.0%}")
    print(f"\nResults: {path}")

    status = 0
    baseline = baseline_path(label)
    if args.save_baseline:
        baseline.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"Saved as the baseline: {baseline}")
    elif baseline.exists():
        found = regressions(summary, json.loads(baseline.read_text(encoding="utf-8")))
        if found:
            print("\nRegressions against the baseline:")
            for line in found:
                print(f"  - {line}")
            status = 3
        else:
            print("No regressions against the baseline.")
    if summary["safety_failures"]:
        status = status or 4
    return status


if __name__ == "__main__":
    raise SystemExit(main())
