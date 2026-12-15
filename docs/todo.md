# Fellowship Curator: to-do

## 2026-12-09

- [x] **Ollama `num_ctx` bug**: the window is set explicitly (8k) and over-long prompts are
      refused instead of silently cut.
- [ ] **Agent model chooser (follows the LLM Parsing tab's model)**
  - [x] Bundled-engine provider (`LlamaServerProvider`), with the size check and cancel
        support.
  - [x] First evals: every Qwen3-VL size scored 15%. The cause was our bug, not the
        models: the tool-schema cleanup deleted the `title` *field* along with Pydantic's
        `title` labels. qwen3:8b guessed the field anyway, and the VL models didn't. Fixed
        in `agent/tools/registry.py`.
  - [x] Re-ran the evals after the fix: VL 8B 100%, qwen3:8b 95%, VL 4B 75%, VL 2B 75%
  - [x] Prompt: call create_events instead of asking in chat, and keep going past
        duplicates. VL 4B went from 75% to 90%; baselines re-saved
  - [x] The assistant uses the Flyers & Screenshots tab's model by default and shows it
        on the tab. Ollama via `FELLOWSHIP_AGENT_BACKEND=ollama` (or `--ollama` in the CLI)
  - [ ] Try a real flyer on a PC with a smaller graphics card (Qwen3-VL 4B): speed and memory
- [x] Rename the tabs: "LLM Parsing" is now "Flyers & Screenshots", "Agent" is now
      "Assistant"
- [x] **Assistant tools for integrations**: `fetch_source` and `add_from_source`. Decisions
      in `docs/plans/agent-integration-tools.md`
  - [ ] Try it on a real source (Gallagher Way or Block Club): only tested on pretend ones
- [ ] **"Screenshot folder" integration** for Instagram stories: phone screenshots sync to
      the PC, then Qwen3-VL reads them into the Review Queue. *Design waiting for approval.*
- [ ] **Trip research** (Tucson): first pick a web-search service with a free tier that
      needs no card, then the design. Needs eval cases with injected page text.

## Loose ends

- [ ] Untracked Block Club page in `tests/fixtures/blockclub/`: commit it as a fixture or
      delete it
- [ ] Real Groq comparison (needs a free API key)
