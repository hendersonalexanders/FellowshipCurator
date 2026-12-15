# Your pieces, in order

> From 2.2 on, Claude built these after the hand-over (2026-12-08). The decisions are in
> the Status table at the top of `agent-roadmap.md`. The interview questions still apply.

Details for each item are in `agent-roadmap.md`. Tick items off as you go.

## M0 · Setup
- [x] **0.1** Install Ollama, pull `qwen3:8b`

## M1 · One round trip
- [x] **1.3** `agent/hello.py` → `round_trip()`
  - Call the model, run the tool, send the result back, call again
  - Decide: does the second call still offer tools?
  - Done: `pytest tests/test_agent_hello.py`
  - Q: *What actually happens in a tool call?*
- [x] **1.4** Move `round_trip()` onto `Conversation`
  - Use `ask()` / `add_tool_result()` instead of `.append`
  - Q: *Where does conversation state live, and why not in the provider?*

## M2 · Loop, tools, guardrails
- [x] **2.1** `agent/loops.py` → `run_agent()`
  - Repeat until there's a final answer or `max_steps` is reached
  - Q: *How do you test an agent loop deterministically?*
- [x] **2.2** `dispatch()`
  - Decide what happens with an unknown tool, bad arguments, or a tool that raises
  - Q: *Why return errors to the model instead of raising them?*
- [x] **2.4** *(optional)* How `find_duplicates` reports a SIMILAR match
- [x] **2.6** Approval gate for `writes=True` tools
  - Decide: after approval, events go to the pending queue (two gates) or straight to accepted (one)
  - Q: *Where does the guardrail live, and why not in the prompt?*
- [x] **2.7** System prompt + untrusted-content policy
  - Q: *How do you defend against prompt injection?*

## M3 · State and limits
- [x] **3.2** Run state machine: the statuses and the moves allowed between them
  - Q: *What happens if the app crashes mid-run?*
- [x] **3.3** Limits: max steps, run timeout, daily token budget
- [x] **3.4** Retry policy: which errors to retry, backoff with jitter
  - Q: *Retryable vs. non-retryable errors, and why jitter?*
- [x] **3.5** Resume a run that was awaiting approval *(with Claude)*
  - Q: *Why does idempotency matter when replaying a write?*

## M4 · Tracing
- [x] **4.1** Redaction rules: what to truncate or leave out of traces
  - Q: *Logs vs. traces?*

## M5 · Evals
- [x] **5.3** Scorer: per-case checks, weights, and what counts as a pass
  - Q: *Outcome vs. trajectory evals? How do you handle non-determinism?*

## M6 · Second provider
- [x] **6.2** Fallback chain: retry → other provider → ask the human
  - Decide what triggers a switch, and make hosted providers opt-in for privacy
  - Q: *What does a failover cost?*
- [ ] **6.3** Interpret the provider comparison for the README
