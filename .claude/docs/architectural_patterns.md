# Architectural Patterns

## 1. LangGraph Linear Pipeline (Agent Orchestration)

The agent uses a 4-node LangGraph `StateGraph` with one conditional edge:

```
resolver -> planner -> tool_executor -> synthesizer -> END
    └── current_step == "error" ──────────────────────> END
```

Assembled at the bottom of `backend/agent/graph.py` (`workflow = StateGraph(AgentState)` through `agent = workflow.compile()`). Each node is a plain function that receives the full `AgentState` TypedDict and returns a partial dict of updated fields. LangGraph merges the returned fields into state automatically.

The resolver's conditional edge is the pipeline's **only** error gate: downstream nodes index `state["race_info"]` directly and assume it is set. Do not add defensive `if not race_info` fallbacks to later nodes — an error step returned by a mid-pipeline node would be silently clobbered by the next unconditional edge.

**Adding a new node**: Define a function matching `(AgentState) -> dict[str, Any]`, register it with `workflow.add_node()`, and insert it into the edge chain.

## 2. TypedDict State Management (Backend)

All agent state flows through a single `AgentState` TypedDict (`backend/agent/state.py`). Fields:

- `race_query` - Original user input string
- `race_info` - Resolved `RaceInfo` TypedDict or `None` (name, year, round, circuit_id — an event slug — track_id, circuit_name, circuit_length_m, location, country, date, is_upcoming, as_of, sessions). `as_of` is the cutoff every result tool answers at; see [ADR-0004](../../docs/adr/0004-past-races-brief-as-of-the-weekend.md).
- `tasks` - List of tool names to execute (strings matching tool function names)
- `tool_results` - List of `ToolResult` TypedDicts tracking each tool's outcome
- `briefing` - Final markdown briefing string or `None`
- `briefing_truncated` - Whether `briefing` is the whole synthesis or only what was written before the LLM stream failed. Orthogonal to `current_step`: a truncated run still reports `"complete"` (see [ADR-0002](../../docs/adr/0002-serve-truncated-briefings.md)). Named for its subject because the state dict is flat — bare `truncated` would not say truncated-what; the stream's `briefing` event nests it under the briefing and so calls it `truncated`.
- `current_step` - Progress marker: "resolving" | "planning" | "gathering" | "synthesizing" | "complete" | "error"

Supporting TypedDicts (`RaceInfo`, `ToolResult`) are flat structures with no nesting beyond `data: dict` on ToolResult. There is no `messages` field and no LangGraph message reducer — the two LLM-calling nodes build local message lists.

**Convention**: Node functions return only the fields they change; LangGraph handles the merge.

## 3. LangChain @tool Decorator Pattern (Tool Interface)

Every data-gathering tool uses the `@tool` decorator from `langchain_core.tools`. Seven tools across four files:

- `backend/tools/fastf1_tools.py` - get_track_info, get_recent_race_results, get_driver_form
- `backend/tools/f1_data_tools.py` - get_recent_top_finishers, get_circuit_winners
- `backend/tools/search_tools.py` - search_f1_news
- `backend/tools/weather_tools.py` - get_race_weather

The other files in `tools/` (`race_resolver.py`, `schedule_cache.py`, `fastf1_helpers.py`) are plain helpers, not LLM-callable tools.

**Convention for all tools**:
- Signature: typed parameters -> `dict[str, Any]`
- Docstring with Args/Returns sections (LangChain uses these for tool descriptions)
- Return `{"error": "message"}` on failure, never raise exceptions
- Tool names must match keys in the `tool_map` dispatch built in `tool_executor_node` (`backend/agent/graph.py`)
- Each tool's invocation arguments are hardcoded per-tool in `_invoke_tool` (`backend/agent/graph.py`)

**Adding a new tool**: Create the `@tool` function in the appropriate tools file, add it to the `all_tools` list at the top of `graph.py`, add its dispatch case in `_invoke_tool`, and add it to `BRIEFING_TOOLS` in `agent/prompts.py` (and to `UPCOMING_ONLY_TOOLS` if a past race must not run it). The plan names tools by string, so the list entry, the dispatch string, and the tool's `.name` must all match. There is no LLM planner (ADR-0006).

## 4. Error-as-Value Pattern (Tools)

Tools never throw exceptions to the caller. Every tool wraps its body in try/except and returns a dict with an `"error"` key on failure. `_invoke_tool` checks for this when building each `ToolResult`:

```python
success="error" not in result
```

This pattern appears uniformly across all 7 tools. The synthesizer receives failed tool results alongside successful ones and generates briefings with whatever data is available (its prompt explicitly tells the model to omit sections whose data is missing rather than invent facts).

## 5. SSE Streaming over Native `astream` (API Layer)

The streaming endpoint's `event_generator` is a single-layer async generator: it iterates
`agent.astream(initial_state, stream_mode=["updates", "custom"])` with `async for` and translates
what comes out into SSE events with typed event names (`status`, `tool_plan`, `race_info`,
`tool_result`, `briefing_delta`, `briefing_reset`, `briefing`, `complete`, `error`).

Asking for two stream modes changes the shape of what `astream` yields: **`(mode, payload)`
tuples**, not the bare `{node_name: partial_state}` dicts a single mode produces. The generator
switches on `mode` first.

- `"updates"` → `{node_name: partial_state}`, one per completed node, as before.
- `"custom"` → whatever a node wrote with `get_stream_writer()`, arriving *while* that node runs.
  Payloads carry a `kind` discriminator, switched on inside the `custom` branch: `briefing_delta`
  and `briefing_reset` from `synthesizer_node`, and `tool_result` from `tool_executor_node` — one per tool the instant
  it completes, rather than as a batch when the node returns.

**Deltas and tool results both come from the node, not the transport.** `synthesizer_node` iterates
`llm.stream()` and writes one custom payload per chunk while accumulating the text;
`tool_executor_node` writes one custom payload per tool from inside its collection loop — that
loop body runs in the node's own thread, not a pool worker, so the writer call is safe there. The
transport stays a dumb translator in both cases.

There is **no thread bridge**. LangGraph's `astream()` runs the graph's synchronous node functions
on anyio worker threads itself, so the event loop is not blocked and node signatures stay
synchronous — `(AgentState, config) -> dict[str, Any]`, no `async`. The `config` is how a node
gets the run's `RunBudget` (`agent/budget.py`): a thread cannot be cancelled from the event loop,
so each node checks the budget's cancel event and deadline itself before it spends. The API layer holds no executor; the only
`ThreadPoolExecutor` in the backend is the tool fan-out inside `tool_executor_node`, which is what
`EXECUTOR_MAX_WORKERS` sizes.

**Timing is the point.** Each event is emitted the instant its node returns, while later nodes are
still running. An earlier version drained the whole stream into a list before emitting anything,
which produced the same events in the same order — but only after the run had finished, making the
progress UI decorative. A change here that reintroduces buffering will pass every ordering test;
`test_stream_delivers_events_while_the_agent_is_still_running` is the one that catches it.

**SSE event schema**:
- `status` -> `{step: string, message: string}`
- `race_info` -> `RaceInfo` fields
- `tool_plan` -> `{tools: string[]}` (the planned tools, announced right after the
  planning `status` and before the `gathering` one, so the frontend knows the full set it is
  waiting on rather than discovering it one `tool_result` at a time)
- `tool_result` -> `{tool: string, success: boolean, cached: boolean}` (one per tool, emitted from
  `tool_executor_node`'s writer as each finishes — not batched from the node's return)
- `briefing_delta` -> `{content: string}` (one increment of the briefing; no semantic boundaries — a delta may be a fraction of a word)
- `briefing_reset` -> `{reason: "model_busy"}` (Gemini answered 503 part way through the prose and the synthesizer is writing the briefing again: drop every delta before this one, painted or still buffered — ADR-0002, as amended 2026-12-18)
- `briefing` -> `{content: string, truncated: boolean, reason?: "model_busy"}` (the full markdown briefing; `reason` only on a truncation Gemini's 503 caused). It no longer means "the briefing is complete" — `truncated` says that. It is retained as a reconciliation anchor: `lib/api.ts` silently swallows malformed frames, so without it a dropped delta would corrupt the rendered document undetectably.
- `complete` -> `{message: "Briefing complete"}` (fires on a truncated run too; `error` does not)
- `error` -> `{message: string, code?: "deadline" | "daily_cap" | "model_busy"}` (generic text — internal exception details are logged, never sent to the client). `model_busy` is a 503 before any prose that could not be retried; the page says it is Google's overload. `daily_cap` — Gemini's daily quota spent mid-run — also carries the cost guard's `retry_after_seconds` and `limit`, and the page renders it as the guard's notice

**The frontend coalesces deltas rather than rendering each one.** See §8 — the wire deliberately carries every delta, and batching is a rendering decision made in `use-briefing.ts`.

## 6. Dynamic Import with SSR Bypass (Frontend 3D)

All Three.js components are loaded via `next/dynamic` with `ssr: false` to prevent server-side rendering failures (Three.js requires browser APIs). The three import sites:

- `frontend/app/showcase/page.tsx` - F1CarShowcase
- `frontend/components/teams/sticky-car-viewer.tsx` - F1HeroScene
- `frontend/components/teams/inspect-modal.tsx` - F1HeroScene

Each dynamic import uses a **direct file path** (`import('@/components/3d/f1-hero-scene')`) — there is no barrel in `components/3d/`. Each includes a loading fallback (placeholder div or null). The 3D components are never imported by server components.

## 7. AsyncGenerator SSE Consumer (Frontend API Client)

The frontend consumes SSE streams via an `async function*` generator (`streamBriefing` in `frontend/lib/api.ts`). The pattern:

1. `fetch()` with POST to the streaming endpoint, forwarding an optional `AbortSignal`
2. `response.body.getReader()` to get a `ReadableStream` reader
3. Manual line-by-line parsing of `event:` and `data:` SSE fields
4. `yield` typed `StreamEvent` objects to the caller
5. A `finally` block cancels the reader so early generator exit (abort, consumer break) tears down the HTTP connection

Event type discrimination uses the **SSE `event:` line**: the generator captures it into `eventType` and a `switch (eventType)` casts each JSON-parsed `data:` payload to the matching `StreamEvent` arm. It never inspects payload field presence — that heuristic was deliberately removed; do not reintroduce it.

The generator is a **pure translator** — it yields every `briefing_delta` the backend sends and does no accumulation. Deciding what to do with them belongs to the consumer, `frontend/hooks/use-briefing.ts`, which drives the generator with `for await...of`.

## 8. React Hooks Local State (Frontend State Management)

No global state store. Briefing state lives in the `useBriefing` custom hook (`frontend/hooks/use-briefing.ts`), which owns:

- `query`, `loading`, `race`, `briefing`, `truncated`, `toolTrace`, `toolPlan`, `error`,
  `statusMessage`, `step`, `startedAt`

plus an `AbortController` ref: each `submit()` aborts any in-flight stream, resets state, and consumes `streamBriefing`; unmount aborts via a `useEffect` cleanup. `BriefingChat` (`frontend/components/briefing/briefing-chat.tsx`) is a slim orchestrator over the hook; child components (`BriefingCard`, `BriefingLoader`, `ToolTrace`, `RaceSelector`) receive data via props only.

**Deltas are buffered in a ref, not in state.** `briefing_delta` events append to a `bufferRef` and a `setTimeout` paints the accumulation every `FLUSH_INTERVAL_MS` (80ms). Setting state per delta would re-parse the whole accumulated markdown string on every one of an estimated 500–1500 deltas — quadratic in the length of the briefing. Ten flushes a second is perceptually continuous.

Two consequences worth keeping:

- **The terminal `briefing` event replaces the buffer, it does not append to it.** That is what makes it a reconciliation anchor, and it doubles as the final flush — so there is no stranded-deltas case to handle separately. Changing it to append would both double the prose and silently drop the anchor's error-correcting job.
- **The flush timer is cleared on unmount and at the start of every `submit()`**, and the event loop `break`s if `abortRef.current` is no longer this request's controller. `bufferRef` is shared across requests, so a stale delta from a superseded stream would not merely paint late — it would prepend itself to the next briefing.

All of the above is pinned by `frontend/tests/use-briefing.test.tsx`, which drives the hook through the real `streamBriefing` over a controllable reader — only `fetch` is faked. Each of those behaviours was verified to fail the suite when deliberately broken.

## 9. Pydantic Request/Response Models (API Contracts)

API input/output shapes are defined as Pydantic `BaseModel` classes in `backend/api/models.py`:

- `BriefingRequest` - `query: str` with `Field(min_length=1, max_length=500)` validation

The streaming endpoint has no `response_model`, since it returns an `EventSourceResponse`. It cannot change its status code once the stream is open, so a failed resolution and an unexpected failure both arrive as `error` events: the resolver's message for the first, the generic text for the second. The `/api/races/{year}` path param is bounded (`ge=1950, le=current year + 1`), so out-of-range years 422 before touching FastF1.

## 10. Prompt Template with Variable Injection

The one LLM prompt in `backend/agent/prompts.py` uses Python `str.format`-style `{variable}` placeholders:

- `SYNTHESIZER_PROMPT`: takes `{race_context}` — the resolved race rendered by `race_context()` in `agent/graph.py` — and `{tool_results}` (JSON-serialized ToolResults), returns the markdown briefing in six fixed sections. Its rules: describe only the circuit in the context, write a past race as of its cutoff without its result, name each result's season, and give a failed or not-applicable source one line in its section.
- `BRIEFING_TOOLS`: the tools every briefing runs, in order; the planner node drops the upcoming-only ones for a past race. Not a prompt — there is no LLM planner (ADR-0006).

Race-name resolution is deterministic, not prompted: the `ALIASES` dict in `backend/tools/race_resolver.py` maps common names ("monaco", "spa", …) to official event names. When adding new races or name aliases, update `ALIASES` — not the prompts.
