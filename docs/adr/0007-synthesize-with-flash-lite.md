---
status: accepted
---

# Briefings are written by Gemini 3.5 Flash-Lite, not 3.6 Flash

[ADR-0006](0006-drop-the-llm-planner.md) made the synthesizer the only Gemini call and let it
wait for whatever was left of the 90s deadline. Once that shipped (Fly v3, 2026-12-18), the
first live briefing still failed. The planner took 0.6s and the tools finished by 5.7s, but
`gemini-3.6-flash` sent no first chunk in the remaining 85s, and the run ended on the deadline
error.

A trivial 7-token prompt, sent from the Fly machine with the production key straight
afterwards:

| Model | Result |
|---|---|
| `gemini-3.6-flash`, `thinkingLevel: low` | no reply in 110s |
| `gemini-3.6-flash`, default thinking | no reply in 110s |
| `gemini-3.8-flash` | 503 "This model is currently experiencing high demand" in 2.4s |
| `gemini-3.5-flash-lite` | answered in 0.5s |

Next, a whole briefing for the 2026 Abu Dhabi Grand Prix, through the real graph and tools on
the same machine with only `LLM_MODEL` overridden. On `gemini-3.5-flash-lite` the first chunk
arrived 5.8s in (0.6s after the tools), and the 3,743-character briefing finished, untruncated,
in 9.0s. The last complete 3.6 Flash briefing, the day before, took 69.7s.

## Decision

`LLM_MODEL` is `gemini-3.5-flash-lite`. Nothing else in the pipeline changes. ADR-0006's
budget-bounded read stays as it is: a fast model simply finishes long before it matters.

## Consequences

- The writing is a smaller model's. The trial briefing kept all six sections in order and its
  standings, form and circuit winners matched the tool data. It also had one fabrication: for a
  race already run, where no weather is gathered, Weather Watch claimed the forecast was "not in
  the forecast yet (available from 2026-12-04)". The prompt's rule about missing or
  not-applicable sources does not hold this model as well. That is a prompt fix, separate from
  this change.
- The saved example briefings in `frontend/data/briefing-examples/` were captured from 3.6 Flash.
  They stay valid: each one is labelled as an example and checked against its own evidence.
- The site's copy names the model. `frontend/tests/model-name.test.ts` reads `LLM_MODEL` and fails
  if the hero badge drifts from it.
- Free-tier limits are per model, so this model's daily quota is separate from the one 3.6 Flash
  had been spending. The guard's spent-day handling does not depend on the model: it reads the
  429's `QuotaFailure`, whichever model sent it.
- Going back to Flash is a one-line change once it answers reliably again. The measurements
  above are the bar to clear: a first chunk well inside the deadline, measured on production.
