---
status: accepted
---

# The planner makes no Gemini call, and the synthesizer reads for the rest of the run

A briefing used to spend two Gemini requests. The planner asked `gemini-3.6-flash` which tools
to run, read for 15s with two attempts, and fell back to a fixed list on any failure. The
synthesizer then wrote the briefing, reading for a fixed 30s for its first chunk. Both timeouts
were sized on 2026-10-02 measurements: the planner answered in about 4.5s and the synthesizer's
first chunk took 9.1s.

On 2026-12-17 a live briefing on production ended on the generic error after 68.1s. The Fly log
showed the synthesizer's stream raising `httpx.ReadTimeout` before its first chunk. Gemini, not
our code, had slowed down:

| Measured 2026-12-17 | Time to first byte |
|---|---|
| Synthesizer, the failed run | over 30s (the read timed out) |
| Synthesizer, a repeat run on production | 26.8s (completed, 69.7s end to end) |
| Planner, the same repeat run | both 15s attempts timed out; fallback list 31.4s in |
| 7-token prompt, `thinkingLevel: low`, `gemini-3.6-flash` | 25.3s, then over 60s on a second try |
| The same prompt on `gemini-3.8-flash` | 27.7s |

A third-party monitor reported a 7-day p95 time to first token of 24.9s for the model on the
Gemini API, so the slowness had not just started that day. Google listed 3.6 Flash as stable,
with no shutdown date, and 3.8 Flash was no faster, so changing the model would not help.

## Decision

The planner node stays, so the stream keeps its "planning" step and its `tool_plan` event, but it
returns `BRIEFING_TOOLS` with the upcoming-only tools removed for a race that has been run. It
makes no Gemini call.

The synthesizer's read timeout is now the run's remaining time, never less than one second and
never more than `BRIEFING_DEADLINE_SECONDS`. The client makes one attempt. A 503 before the first
chunk is still retried once, but only while the 2s wait leaves `SYNTHESIZER_MIN_READ_SECONDS`
(30s).

## Why

- In production the planner had already stopped choosing. In the run measured on 2026-12-17
  both of its attempts timed out and it fell back to the fixed list 31s in. In the failed run,
  the planner and the tools together took 38s. All the planner added was waiting.
- Each briefing now costs one Gemini request instead of two to three. On the free tier's shared
  20 a day, that at least doubles the number of briefings the site can serve.
- A fixed 30s read gave up on runs that still had most of their deadline. With no planner call
  and a fan-out normally done in 5 to 15s, the synthesizer gets 65 to 85s for its first chunk.
  That is longer than every first chunk measured that day, except possibly the test prompt
  that ran past 60s: curl gave up on it at 60s, so its real time is unknown.

## Consequences

- `get_recent_race_results` is still a registered tool, but no briefing runs it, because only the
  LLM ever chose it. Whether it joins `BRIEFING_TOOLS` or is removed is a separate decision.
- A spent Gemini day is now found by the synthesizer, after the tools have run, instead of by the
  planner before them. That costs a fan-out's OpenF1 requests, and a Tavily credit for an upcoming
  race, but only on the first run to find it, because the route then closes the guard until
  Pacific midnight.
- Each read is bounded by what the run had left when the stream opened, not by 30s, so a stream
  that stalls mid-reply can hold its worker thread past the deadline. The run is still bounded:
  the route ends the response at the deadline plus its grace period, and Gemini ends the request
  at `X-Server-Timeout`.
- A timeout that rounds to 0 ms means no timeout to google-genai, so `_read_seconds` has a floor
  of one second. A run with under a millisecond left can overrun by at most that second.
- When Gemini's latency returns to October's levels, briefings simply finish sooner. Nothing
  needs to be tuned back.

## Amended 2026-12-18

This shipped, and Gemini 3.6 Flash then sent no first chunk within the run's remaining 85s.
[ADR-0007](0007-synthesize-with-flash-lite.md) moved the synthesizer to `gemini-3.5-flash-lite`.
The budget-bounded read is unchanged.
