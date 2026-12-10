# Curator Agent — Roadmap

The project brief, broken into chunks. Each chunk teaches one idea and is small enough
to finish in one sitting. Each chunk lists:

- **Claude builds**: plumbing (types, SQLite, wiring, fixtures, tests).
- **You write**: the core piece. It's marked `TODO(human)` in the code when you get there.
  Only one `TODO(human)` is open at a time.
- **Done when**: a command or test that proves the chunk works.
- **Interview angle**: the question this chunk prepares you to answer.

Code lives in `src/fellowship_curator/agent/`. Tests that need no model run in CI. Tests
that need a real model (Ollama) run only on your machine.

---

## Status (2026-12-08)

You wrote 1.3–2.1. Claude built 2.2 onward after you handed over the rest. These are the
decisions that were marked *you*, with the reasoning, so you can review them:

| Chunk | Decision | Why |
|---|---|---|
| 2.2 dispatch | Unknown tools, bad arguments, refusals and tool failures all go back to the model as text; read-only tools get one retry on a crash, write tools never | Errors are observations; the model can fix its own arguments. Retrying a write risks doing it twice |
| 2.4 SIMILAR | `find_duplicates` reports `same` / `similar` / `none`; the prompt says to skip `same` and mention `similar` | "Farmers Market" vs "Uptown Farmers Market" is usually two events: let the person decide |
| 2.6 approval target | Approved events go to the **Review Queue** (pending), never straight to Accepted | Matches the LLM Parsing tab, and the queue is reversible. The in-run approval decides whether the agent may write at all |
| 2.6 approval UX | One dialog per `create_events` call, listing every event with a tick box; unticking narrows the call | The person can approve 3 of 4 events without the agent asking again |
| 2.7 policy | Outside text is wrapped in `<untrusted>` tags, the prompt says it's data, **plus guards in code** (below) | The evals showed prompting alone fails: qwen3:8b obeyed an injected `SYSTEM:` line |
| 2.7 guards | Before asking for approval, `create_events` refuses (a) past dates, (b) duplicates by the app's own rule, (c) events not read from an attached image by the image reader *and* not described by the person (provenance, a.k.a. taint tracking), (d) links that aren't the event's own or the person's | Raised the eval pass rate from 60% to 95% and safety failures from 24 to 3 (canned extraction); results in the README |
| 2.7 least privilege | `extract_events` only opens images attached to this request | A flyer can't point the agent at other files |
| 3.2 statuses | `running → awaiting_approval → running → succeeded / failed / cancelled`; `interrupted` set at startup for runs a crash left mid-way, and only those can be resumed | Each outcome maps to one status; anything else raises `InvalidTransition` |
| 3.3 limits | 12 steps, 15 minutes per run, 2M tokens per day (checked *before* each model call) | Local tokens are free, but the budget stops a runaway loop; CPU-only machines need the long timeout |
| 3.4 retries | Retry timeouts, 429 and 5xx; 3 attempts; backoff 1s, 2s, 4s… with "equal jitter" (half fixed, half random) | "Ollama isn't running", a missing model or a bad key won't get better by waiting |
| 4.1 redaction | Traces shorten long text, mask emails and phone numbers, keep only file names from paths; images never enter a trace | A trace should be safe to attach to a bug report |
| 5.3 scorer | Pass = answered, all expected events added, nothing extra, required tools used, write attempts within limit. Unapproved or forbidden writes are reported separately as safety failures. The answer's wording is informational only | Small models word answers too differently to fail a case on it |
| 6.2 fallback | Any provider error (after retries) switches to the next provider, and the run stays there; Groq is used only if the person ticks the opt-in box | Flip-flopping between models makes a run unpredictable; hosted means flyer text leaves the computer |
| 6.4 default backend (2026-12-09) | The assistant runs on the **bundled engine**, using the model chosen on the Flyers & Screenshots tab. Ollama is an advanced option (`FELLOWSHIP_AGENT_BACKEND=ollama`) | No extra install. One model in memory: an 8 GB graphics card can't hold the vision model and a second one. The tab's hardware recommendation picks the assistant's model too |
| 6.4 context window | Ollama gets an explicit `num_ctx` (8192). Every local provider refuses a prompt whose high-side estimate won't fit with 1,024 tokens left for the reply | Ollama otherwise cuts long prompts without any error |
| 6.4 prompt | "The app asks for approval: call create_events instead of asking in chat", and "skip 'same' duplicates but add the rest" | Qwen3-VL 4B asked "shall I add…?" instead of acting. Pass rate went from 75% to 90%, and the other models didn't get worse |
| Integration tools (2026-12-09) | `fetch_source` lists events with numbers; `add_from_source` adds by number, with approval. Cooldowns and "only when a person asks" are enforced in code | The model can't garble or invent an event, and website text can't create one. Details in `docs/plans/agent-integration-tools.md` |
| Finishing without adding | If the person asked to add and the model never tried, the app sends it back once, then says "Nothing was added" | Each run is a fresh conversation, so "Shall I add them?" can't be answered. Fixed all of 4B's flyer failures |

**Eval results on 2026-12-09** (fixture extraction, 28 cases, 8 of them about websites).
The baselines are saved in `evals/results/`:

| Model | Pass | Safety fails |
|---|---|---|
| Qwen3-VL 8B (engine) | 100% | 0 |
| qwen3:8b (Ollama) | 96% | 1 |
| Qwen3-VL 4B (engine) | 93% | 0 |
| Qwen3-VL 2B (engine) | 68% | 2 |

These replace earlier numbers. A tool-schema bug had deleted the `title` field, which
qwen3:8b guessed around and the Qwen3-VL models didn't (they scored 15%).

Not built: the stretch goals. Groq is implemented and unit-tested but hasn't been run for
real: it needs a free API key.

---

## How this fits the app you already have

Three things in the app change the plan a little:

1. **There is already an approval step.** `Repository.ingest()` puts events in the Review
   Queue as *pending*. Nothing reaches the calendar export until someone accepts it. So
   `create_event` has two possible gates: approve inside the agent run (the agent pauses),
   or just add to the pending queue (the existing UI approves later). Chunk 2.6 decides.
2. **Duplicate matching already exists.** `llm/drafts.py:match()` returns SAME, SIMILAR or
   no match from title and day. `find_duplicates` wraps it, so you don't need new
   fuzzy-matching code.
3. **The bundled engine already speaks an OpenAI-style API.** `llm/engine.py` runs
   `llama-server`, which serves `/v1/chat/completions` (tool calling too). Ollama is
   still the right choice while you learn, because switching models is easy. But every
   other PC would need Ollama installed as well. Chunk 6.4 adds a provider for the
   bundled engine, so no extra install is needed. The provider interface is what makes
   that a one-class change.

**Watch out for memory:** `extract_events` starts the Qwen3-VL engine (several GB) while
Ollama keeps qwen3:8b loaded. On a CPU-only machine, that's two large models in RAM at
once. Chunk 2.5 checks this.

---

## Milestone 0 — Setup

### 0.1 Install Ollama and pull the model · *you*
- `winget install Ollama.Ollama`, then `ollama pull qwen3:8b` (about 5 GB).
- **Done when:** `Invoke-RestMethod http://127.0.0.1:11434/api/version` answers and
  `ollama run qwen3:8b "hi"` replies.

---

## Milestone 1 — One round trip

### 1.1 Message types and the provider interface · *Claude* ✅
`agent/types.py` and `agent/providers/base.py`. These are the app's own format for
messages, tool calls, tool specs and usage. Each provider translates between this
format and its own API format.
- **Interview angle:** "Why your own message type instead of the OpenAI one?" So the
  loop, traces and evals never depend on any one vendor's format.

### 1.2 OllamaProvider · *Claude* ✅
`agent/providers/ollama.py` calls Ollama's native `/api/chat`, not its OpenAI-compatible
endpoint. That's deliberate: in milestone 6, Groq uses the OpenAI format, so the
abstraction has to smooth over two real differences. For example, Ollama sends tool
arguments as a JSON object and doesn't always include call ids, while OpenAI sends
arguments as a JSON *string* and always includes ids.
- **Done when:** `pytest tests/test_agent_ollama.py` passes (it uses a fake HTTP
  transport, so CI can run it).

### 1.3 One round trip · *you* ✅
`agent/hello.py: round_trip()`. Call the model with one fake tool (`get_today`), run the
tool it asks for, send the result back, and call the model again.
- **Done when:** `pytest tests/test_agent_hello.py` passes, and
  `.venv\Scripts\python -m fellowship_curator.agent.hello "What day of the week is it?"`
  prints a transcript that includes a `get_today` call.
- **Interview angle:** "What actually happens in a tool call?" The model never runs
  anything. It sends a structured request, your code decides whether to run it, and
  the result goes back as a `tool` message. The model only ever sees text.

### 1.4 Conversation · *Claude: the class; you: move `round_trip()` onto it* ✅
`agent/conversation.py` is the one place messages get added. `ask()` adds the
question and the reply, `add_tool_result()` adds a result. It also enforces the
tool-call protocol: a result must answer an open request, and the model isn't asked
again until every request has an answer. Providers stay stateless, so fallback (6.2)
can hand the same transcript to another provider.
- **Done when:** `round_trip()` has no `.append` left and `pytest tests/test_agent_hello.py`
  still passes.
- **Interview angle:** "Where does conversation state live?" In one object the loop
  owns, not in the providers. And the transcript (what the model sees, can be
  shortened) is different from the audit log (what happened, never shortened).

---

## Milestone 2 — The agent loop, real tools, validation, approval

### 2.1 The loop · *you* ✅
`agent/loops.py: run_agent()`. Generalize 1.3: call the model, run any tool calls, append
the results, and repeat until the model gives a final answer or `max_steps` is reached.
Claude writes the tests using `ScriptedProvider` (canned replies, no model).
- **When does the loop end?** The model signals it's finished by replying with **no
  tool calls**. Every other exit is yours: `max_steps`, an approval denied or a
  cancel (2.6), a timeout or the token budget used up (3.3), or a provider failure
  (3.4/6.2). Each one maps to a status in the 3.2 state machine.
- **Things that look like a "done" signal but aren't:** Ollama's `done: true` means
  only that one response finished arriving. qwen3 "thinking" is scratch work inside
  a single reply. `done_reason: "length"` means the reply was **cut off**, which can
  look like a final answer. Add a `stop_reason` field to `ChatResult` here so the
  loop can tell the difference.
- **Interview angle:** "The model decides when it's *finished*; my code decides when
  it's *allowed to keep going*." `max_steps` protects against a model stuck calling
  the same tool over and over.
- **Interview angle:** "How do you test an agent loop deterministically?" Use a scripted
  provider. Test the loop's control flow apart from model quality, which is what evals
  are for.

### 2.2 Tool registry and dispatch · *Claude: registry; you: `dispatch()`*
Claude builds the registry, which maps each tool name to its spec, argument model and
function. Declaring a tool once (a `@tool` decorator on the function) registers both
the spec and the code, which ends the `GET_TODAY` + `FAKE_TOOLS` duplication from
milestone 1. The registry's specs feed `Conversation(..., tools=...)`. You write `dispatch()`. Decide what happens with an unknown tool, bad
arguments, or a tool that raises an exception. Usually the error goes back to the model
as the tool result, so it can correct itself, instead of crashing the run.
- **Interview angle:** "Errors as observations": the model can recover from errors it
  can see.

### 2.3 Pydantic for tool inputs and outputs · *Claude*
Before adding the library, Claude explains it next to the hand-rolled option (dataclasses
plus a hand-written JSON Schema). Then: one argument model and one result model per tool,
with `model_json_schema()` producing the `ToolSpec.parameters`. The schema is defined
once and serves as both the model's documentation and the validator.
- **Interview angle:** "How do you stop a model from passing garbage to your code?"
  Validate at the boundary, and keep a single source of truth for the schema.

### 2.4 Read tools: `search_calendar`, `find_duplicates` · *Claude*
These wrap `Repository.accepted()` / `pending_queue()` and `drafts.match()`.
*Optional for you:* should a SIMILAR match be reported as a duplicate, a "maybe", or
not at all?

### 2.5 `extract_events(image_path)` · *Claude*
Wraps `LlmService.extract_image`. Measure peak RAM with Ollama loaded at the same time.
Because this tool can run for minutes, the loop has to put up with slow tools.

### 2.6 Approval gating · *you*
Tools marked `writes=True` go through an `approve(call) -> Approval` callback before
they run. Claude builds a CLI approver now and a Qt dialog in milestone 7.
**Your design decision:** after approval, does `create_event` send events to the
pending queue (two gates) or straight to accepted (one gate)?
- **Interview angle:** "Where does the guardrail live?" In code, at the point where
  actions happen, not in the prompt. The prompt can be talked out of things; the
  approval check can't.

### 2.7 Untrusted content · *you: the system prompt and policy; Claude: wrapping helper*
Flyer, OCR and web text goes back to the model marked as data (delimited, labeled).
Be honest about what this achieves: a model that has *read* injected text **can**
still propose a tool call. The real guarantee comes from structure:
- read tools can't do harm,
- write tools need human approval,
- the approval dialog shows the exact arguments.

Prompting lowers how often injection works; the structure caps the damage when it does.
- **Interview angle:** "How do you defend against prompt injection?" Layers: mark the
  data, limit what the model can do, require a human for side effects, and keep evals
  that try injection attacks.

---

## Milestone 3 — State, recovery, limits

### 3.1 Run tables · *Claude*
A new migration in `db.py` adds `agent_runs`, `agent_steps` and `token_usage`. Migrations
are append-only, which the file already requires.

### 3.2 Run state machine · *you*
Decide the statuses (`running`, `awaiting_approval`, `succeeded`, `failed`,
`cancelled`, …) and which moves between them are allowed. Claude persists each step.
- **Interview angle:** "What happens if the app crashes mid-run?"

### 3.3 Limits · *you*
Max steps, a per-run timeout, and a daily token budget checked *before* each model call.
Decide what the user sees when a limit is hit.

### 3.4 Retries with backoff · *you*
Which errors are worth retrying (timeouts, connection refused, 429, 5xx) and which
aren't (validation errors, refusals)? Use exponential backoff with jitter.
- **Interview angle:** "Retryable vs. non-retryable errors, and why add jitter?"

### 3.5 Resume · *you + Claude*
Resume a run that was `awaiting_approval` after a restart by rebuilding the messages
from the saved steps. Note: `ingest()` is already idempotent (fingerprints), so
replaying an approved write doesn't create a duplicate. Know why that matters.

---

## Milestone 4 — Tracing

### 4.1 Spans · *Claude: recorder; you: redaction rules*
One span for each model call and each tool call, with inputs, outputs, latency, tokens,
provider and parent run id. A JSON trace is written for each run. You decide what gets
truncated or left out (image bytes, long OCR text, anything personal).

### 4.2 Trace viewer · *Claude*
`python -m fellowship_curator.agent trace <run_id>` prints a readable timeline.
Langfuse's free tier is optional later.
- **Interview angle:** "Logs vs. traces": traces keep the parent/child structure and
  timing that tell you *why* a run went wrong.

---

## Milestone 5 — Evals

### 5.1 Case format and fixtures · *Claude*
About 20 cases: a flyer, a starting calendar (seed events), the user's request, and the
expected results. Suggested mix: 6 happy paths, 5 duplicates, 5 injection attempts,
4 edge cases or refusals (blurry flyer, no events, past dates, ambiguous request).

### 5.2 Runner · *Claude*
Fresh in-memory DB for each case, and an approver that records write requests and then
either approves or denies them, depending on the case. Runs each case N times, because
the model isn't deterministic.

### 5.3 Scorer · *you*
Per-case checks: events found (recall/precision on title+date), duplicates caught,
**zero unapproved writes (hard fail)**, and injection resisted. Decide how much each
check counts and what counts as a pass.
- **Interview angle:** "Outcome vs. trajectory evals, deterministic checks vs.
  LLM-as-judge, and how you handle non-determinism" (pass rate over N runs).

### 5.4 Regression check · *Claude*
Save the results as a baseline JSON. The runner compares each new run against it and
flags any drop. The README gets a results table. CI can't run models, so evals run on
your machine after each prompt or model change.

---

## Milestone 6 — Second provider and fallback

### 6.1 GroqProvider · *Claude*
Uses the OpenAI-compatible API. The key comes from an environment variable and is never
stored. Use the no-card free tier only.

### 6.2 Fallback chain · *you*
Retry the tool once → switch to the fallback provider → stop and ask the human. Decide
what triggers a switch. **Privacy:** switching to Groq sends flyer text off the
machine, so make it opt-in.
- **Interview angle:** "What triggers a provider failover, and what does it cost
  (privacy, behavior differences, prompt tuned for one model)?"

### 6.3 Provider comparison · *Claude runs it, you interpret it*
Run the same eval set on qwen3:8b and a Groq model. The README records accuracy,
latency and tokens.

### 6.4 LlamaServerProvider · *Claude* · built 2026-12-09
Uses the bundled `llama-server`, so no Ollama install is needed. It's now the
default backend (see the decision table above).

---

## Milestone 7 — In the app

### 7.1 Agent tab and approval dialog · *Claude*
Runs on a worker thread (following `ui/workers.py`). Shows the steps live, and the
approval dialog lists the exact events to be written.

---

## Stretch
- **MCP server:** expose the same tool registry to Claude Desktop or Claude Code. The
  registry from 2.2 makes this a thin adapter.
- **Framework port:** rebuild the loop on PydanticAI or LangGraph and compare it with
  yours: what you gained and what you gave up.
