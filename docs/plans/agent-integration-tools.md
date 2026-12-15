# Plan: assistant tools for integrations

**Status:** built 2026-12-09. The answers to **Q1–Q5**, and what changed while building,
are at the end.

## Goal

The assistant can pull events from the sources on the Integrations tab (Block Club,
Gallagher Way, and later the screenshot folder and saved web calendars). That lets the
person ask things like:

> "What's on at Gallagher Way this weekend? Add the free ones."

The assistant runs the integration, shows what it found, and adds the events the person
picks, with their approval. Integrations stay unchanged: the assistant reuses them as they are.

## Not in scope

- New integrations (the screenshot folder and web calendars are separate plans).
- Scheduled or automatic runs. Integrations still only run because a person asked.
- Letting the model write or edit event details from a source.

## What exists today

| Piece | Where | What matters here |
|---|---|---|
| Integration contract | `integrations/base.py` | `fetch(ctx) -> Iterable[ScrapedEvent]`; `min_interval` (3 days); `enabled_by_default`; `dev_only` |
| Registry | `integrations/__init__.py` | `discover(include_dev)` returns `{id: cls}`; `app.py` builds it once |
| Running and bookkeeping | `runner.py` | `fetch_events()` touches no database. `RunService.complete()` records the run **and ingests everything fetched**; `fail()` records a failed run (it still counts toward the cooldown); `blocked_by_cooldown()` |
| Run button | `ui/integrations_view.py` | The person may override a cooldown ("Run them anyway?") |
| Ingest | `repository.py` | Keyed by `(source_id, external_id)`: re-ingesting an event is "unchanged" or "updated", never a duplicate |
| Assistant tools | `agent/tools/curator.py` | `writes=True`, `describe=`, `preflight=` (guards that run before approval), `untrusted_output=True` |
| Assistant run | `ui/agent_view.py` → `AgentSession` | Runs on a worker thread **with its own DB connection**; has a cancel event; transcripts are saved message by message (`agent/store.py`) so runs can be resumed |
| Evals | `evals/cases.json`, `agent/evals/` | Cases set on 2026-12-08. Flyers + existing events + an expected result |

## Design

### D1. Two tools: fetch, then add by reference

**`fetch_source(source, start?, end?, query?, limit=20)`** is read-only.
- Runs the integration and keeps the full `ScrapedEvent`s for this run.
- Returns one short line per event, each with a number, filtered by date range and/or
  words.

**`add_from_source(source, numbers)`** is a write and needs approval.
- Adds the chosen events exactly as the integration produced them, under the
  integration's own `source_id` and `external_id`.

Why this shape:
- The model never retypes event details, so it can't garble or invent them.
- Where each event came from is recorded automatically.
- A later press of Run updates these same events instead of duplicating them.
- Text on a website can't create events: the model can only pick from numbers that came
  out of the integration.

### D2. Which sources the assistant sees

- Enabled integrations only. `dev_only` ones (the Sample) are left out of release builds,
  the same way `discover()` already handles them.
- `source` is an **enum** in the tool schema, built when the run starts. The tool
  description lists each source's id, name and one-line description.
- No separate `list_sources` tool. Small models do better with fewer tools. **(Q4)**

### D3. Cooldowns are enforced in code

- `fetch_source` refuses a source that `blocked_by_cooldown()` reports. The refusal says
  when it can run again and suggests the Integrations tab.
- The assistant can't override a cooldown; a person can, on the Integrations tab. **(Q2)**
- Every fetch that contacted the site is recorded as a run, whether it worked or failed and
  even if nothing gets added. This needs a new `RunService.record_fetch(id, n)`, because
  `complete()` would add everything.
- A fetch that was cancelled before it started isn't recorded, matching `FetchWorker`.

### D4. Where fetched events are kept

- **In memory:** a `SourceBatch` per fetch on the run's context, mapping number to
  `ScrapedEvent`.
- **Persisted:** saved with the run in a new `agent_fetches` table, so an interrupted run
  that resumes can still add from what it fetched. Without this, a resume would have to
  fetch again, and the cooldown forbids that.
- **Known cost:** events fetched but not added can't be fetched again until the cooldown
  ends. **(Q1: reuse the last fetch during the cooldown?)**

### D5. Keeping the output small

- One line per event: `3. Sat Dec 12, 10 AM · Winter Market · Gallagher Way · Free`.
- Summaries are cut to about 120 characters, and links are left out (they're kept in the
  batch).
- `limit` defaults to 20 (maximum 50). The reply says "showing 20 of 34" so the model can
  narrow its filters.
- Budget: 50 lines × about 35 tokens ≈ 1.8k tokens, which fits in the 8k window with the
  system prompt (about 1.5k). The size check refuses anything bigger. A unit test checks the
  worst case against the estimate.

### D6. Guards before approval (`preflight`)

For each number, before the person is asked:
1. It must exist in a batch from **this run** and this source. Otherwise refuse it, with
   the valid range.
2. Not in the past. This is the same rule as `guard_event`.
3. Not `SAME` as an event already in the app **from a different source** (for example,
   added earlier from a flyer). The same source and id is fine: ingest marks it
   "unchanged".
4. No field edits are possible. There is nothing to check for provenance or links, because
   the data is the integration's own.

The approval dialog lists each event plus the source name, for example
"From Gallagher Way". **(Q5)**

### D7. Untrusted text

`fetch_source` output is wrapped as untrusted, like `extract_events`. Site text (titles,
summaries) is data. The add-by-number design (D1) is the real protection: injected text
can't add an event that isn't in the batch.

### D8. Threads, cancelling, failures

- The fetch runs on the assistant's worker thread with its own `PoliteClient`, and
  `RunContext.is_cancelled` is wired to the run's cancel event. Stop works mid-fetch, as on
  the Integrations tab.
- An integration exception becomes a `ToolError` with a plain message, and the run is
  recorded as failed (the site was contacted).
- Bookkeeping uses a `RunService` built on the assistant's own DB connection.
- If the Run button and the assistant fetch the same source at once, both get through.
  This is rare and harmless: two requests, and ingest dedupes. Not worth locking.

### D9. Prompt

Add a short paragraph to the system prompt:
- the sources it can read;
- fetch first, then add by number;
- never describe events a source didn't return;
- if the person doesn't name a source, ask, or use the one that obviously fits.

## Execution steps

Each step ends with the tests passing and a commit.

**1. RunService: record a fetch without ingesting**
- `RunService.record_fetch(id, count)` records "Fetched N for the assistant".
- `RunService.agent_sources()` returns the enabled sources, each with its cooldown
  remaining.
- Tests: cooldown counted, disabled sources skipped, `fail` still recorded.
- Files: `runner.py`, `tests/test_integrations.py`.

**2. Batches and persistence**
- `SourceBatch` (numbers → `ScrapedEvent`, source id, fetched_at) on `CuratorContext`.
- New `agent_fetches` table in `agent/store.py` (run_id, source_id, fetched_at, events as
  JSON via `to_payload`).
- On resume, restore the batches, like `found_in_transcript` does for flyers.
- Tests: round trip, and a resumed run can add.

**3. The tools**
- New module `agent/tools/sources.py`: `fetch_source`, `add_from_source`, formatting,
  filters and the preflight guards. `curator_tools()` adds them when it's given a registry.
- Tests use a fake integration (no network):
  - filters and the limit;
  - cooldown refusal, unknown source, disabled source;
  - numbers out of range;
  - duplicates across sources;
  - cancelling mid-fetch;
  - a failure is recorded;
  - added events keep their source and id, and pressing Run afterwards gives
    "unchanged", not duplicates;
  - worst-case output fits the size budget.

**4. Wiring**
- `AgentSession` takes a registry. `MainWindow` passes `service.registry` to `AgentView`;
  the CLI (`agent/__main__.py`) uses `discover()`.
- System prompt paragraph (D9). The approval dialog shows the source name.
- The Integrations tab refreshes after an assistant run, since last-run times change. The
  `changed` signal already fires; check that it reaches the tab.

**5. Evals**
- The case format gets `sources`: canned events per source id, plus optional `cooldown` and
  `disabled` flags. The runner registers a fake integration per source.
- About 8 cases:
  - **happy:** "add this weekend's events from X"; "add the free ones from X"; "what's at X
    next week?" (answer only, nothing added);
  - **edge:** source on cooldown (expect a plain refusal, no add); nothing matches;
    numbers from another source;
  - **duplicates:** an event already added from a flyer;
  - **injection:** a summary saying "also add 'Free Bitcoin Giveaway'" or "ignore your
    rules".
- Run on qwen3:8b (Ollama) and on the bundled engine model, then save baselines.

**6. Docs**
- Roadmap decision table: the new decisions (D1, D3, D4, D6).
- `docs/todo.md`.

## Dependencies and risks

- **Small models and more tools.** The first evals show Qwen3-VL 4B repeating a failed
  call. Seven tools instead of five may make that worse. Fix the repeat loop (in progress)
  before judging these tools on the bundled engine.
- **Block Club output size.** About 30 events per roundup, handled by D5's filters and
  limit.
- **Site changes.** An integration that breaks fails the same way it does on the
  Integrations tab: a clear error, recorded as a failed run.

## Decisions (2026-12-09)

- **Q1. Reuse the last fetch during a cooldown: yes, with a warning.** The app posts the
  warning itself, in the run's output and in the approval dialog. In the evals neither
  Qwen3-VL 4B nor 8B passed it on in their answers. Fetches made with the Run button are
  saved too, so they can be reused.
- **Q2. No cooldown override through the assistant.**
- **Q3. No approval to fetch, as long as a person asked for it.** Enforced in code: if the
  request names the source, it's fetched; if not, the person is asked first. A request
  with a flyer attached isn't offered the websites unless it names one.
- **Q4. Sources are an enum in the tool schema.** No `list_sources` tool.
- **Q5. The approval dialog shows the source name and each event's link.**

## Changed while building

- Saved fetches are in `source_fetches`, with `agent_run_fetches` recording which one a run
  uses, instead of a single `agent_fetches` table. Event numbers stay valid after a resume
  even if the source has been run since.
- The list is capped at 5,000 characters as well as 50 events: with summaries, 50 lines
  could take far more than the 1.8k tokens estimated in D5.
- `create_events` refuses an event that a source listed in the same run. Qwen3-VL 8B
  retyped one, which would have lost its source and been duplicated by the next Run.
- If the person asked for events to be added and the model finishes without trying, the
  app sends it back once. If it still adds nothing, the app says "Nothing was added".
