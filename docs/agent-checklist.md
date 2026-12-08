# Your pieces, in order

Details for each item are in `agent-roadmap.md`. Tick items off as you go.

## M0 · Setup
- [x] **0.1** Install Ollama, pull `qwen3:8b`

## M1 · One round trip
- [x] **1.3** `agent/hello.py` → `round_trip()`
  - Call the model, run the tool, send the result back, call again
  - Decide: does the second call still offer tools?
  - Done: `pytest tests/test_agent_hello.py`
  - Q: *What actually happens in a tool call?*

## M2 · Loop, tools, guardrails
- [ ] **2.1** `agent/loop.py` → `run_agent()` ← **next**
  - Repeat until there's a final answer or `max_steps` is reached
  - Q: *How do you test an agent loop deterministically?*
- [ ] **2.2** `dispatch()`
  - Decide what happens with an unknown tool, bad arguments, or a tool that raises
  - Q: *Why return errors to the model instead of raising them?*
- [ ] **2.4** *(optional)* How `find_duplicates` reports a SIMILAR match
- [ ] **2.6** Approval gate for `writes=True` tools
  - Decide: after approval, events go to the pending queue (two gates) or straight to accepted (one)
  - Q: *Where does the guardrail live, and why not in the prompt?*
- [ ] **2.7** System prompt + untrusted-content policy
  - Q: *How do you defend against prompt injection?*

## M3 · State and limits
- [ ] **3.2** Run state machine: the statuses and the moves allowed between them
  - Q: *What happens if the app crashes mid-run?*
- [ ] **3.3** Limits: max steps, run timeout, daily token budget
- [ ] **3.4** Retry policy: which errors to retry, backoff with jitter
  - Q: *Retryable vs. non-retryable errors, and why jitter?*
- [ ] **3.5** Resume a run that was awaiting approval *(with Claude)*
  - Q: *Why does idempotency matter when replaying a write?*

## M4 · Tracing
- [ ] **4.1** Redaction rules: what to truncate or leave out of traces
  - Q: *Logs vs. traces?*

## M5 · Evals
- [ ] **5.3** Scorer: per-case checks, weights, and what counts as a pass
  - Q: *Outcome vs. trajectory evals? How do you handle non-determinism?*

## M6 · Second provider
- [ ] **6.2** Fallback chain: retry → other provider → ask the human
  - Decide what triggers a switch, and make hosted providers opt-in for privacy
  - Q: *What does a failover cost?*
- [ ] **6.3** Interpret the provider comparison for the README
