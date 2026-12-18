---
status: accepted
---

# Serve Truncated Briefings rather than failing the request

The synthesizer streams its prose out as Deltas while it writes. When the LLM iteration dies
partway, the prose already written is worth reading, so `synthesizer_node` catches the exception
and returns what it has with `briefing_truncated: True` instead of propagating. Truncation is a
property of the Briefing, not a Step — a Truncated run still reports `current_step: "complete"`.

This extends the error-as-value discipline the Tools already follow to the last node in the
pipeline that still raised. Nothing in the pipeline now raises.

## The invariant we gave up

Before this change, a terminal `briefing` event meant *the Briefing is complete*. It no longer
does; it means *this is the whole Briefing we have*, complete or not, and the `truncated` field
says which. Anything reading the terminal event as a completeness signal is now wrong.

## Considered options

**A new `truncated` Step.** Rejected. `routes.py` 500s on `current_step == "error"` and the
frontend renders Steps as a linear progress track, so a sixth Step would have to be threaded
through both, and every existing `== "complete"` check would silently start missing truncated
runs. Truncation is orthogonal to *where the pipeline got to*: the pipeline got to the end either
way. Keeping the Step set closed also keeps `error` meaning exactly "Resolution failed".

**Emitting an `error` event alongside the truncated `briefing`.** Rejected more firmly. It would
contradict `current_step: "complete"`, and `use-briefing.ts` pipes error text into a red ❌ banner
— a provider exception in alarm styling directly above perfectly readable prose reads as
"everything broke". The marker belongs *after* the prose, calm, and it is the `truncated` field's
job. `BriefingCard` renders it as a quiet line beneath the briefing, separated by a rule.

**Letting the sync `/api/briefing` endpoint keep propagating.** Rejected. The node owns
truncation, so the transport stays a dumb translator and *both* endpoints get the behaviour for
free. `agent.ainvoke()` would otherwise have no partial to return at all.

## The ≥1 Delta rule

A synthesis that produced no prose at all is **not** Truncated — there is no Briefing to deliver.
It emits `error` and no `briefing` event. Truncation describes an unfinished deliverable, and
zero prose is not an unfinished deliverable; it is an absent one.

## Consequences

**The terminal `briefing` event now rests on a weaker justification.** It was originally kept
because it was emitted *iff* the Briefing was complete. That is gone. It survives as a
reconciliation anchor instead: `lib/api.ts` silently swallows malformed frames, so without a
terminal full-content event a dropped Delta would corrupt the rendered document undetectably.
That is a real job, but a smaller one — do not defend the event on completeness grounds.

**A bare `except` around an LLM call followed by `current_step = "complete"` looks like a
swallowed bug.** It is not. This ADR is the thing to read before "fixing" it.

**Both LLM-calling nodes now degrade, but on different terms.** The planner degrades
unconditionally — any failure falls back to `DEFAULT_TOOLS`, because a fallback plan always
exists (see `test_planner_degrades_to_default_tools_when_the_llm_call_fails`, and ADR-0001, which
made that change when a free-tier 429 became normal operation). The synthesizer has no fallback
prose to fall back *to*, so it degrades only once the stream has produced some: with prose in
hand it truncates, with none it raises. The asymmetry is in what each node can substitute when
the model is unavailable, not in whether it is allowed to. (Amended 2026-10-13, below: a spent
Gemini day is the one planner failure that does not degrade.)

**Real streaming introduced a schedule-cache interleaving hazard**, and this ADR is where it is
recorded rather than fixed. `finally: clear_schedule_cache()` used to be safe by accident — the
whole graph completed inside an executor before the first yield. It no longer does. A client
disconnect during *gathering* fires the cleanup while tool threads are still calling
`get_schedule()` against a wiped cache, causing pointless re-fetches and confusing logs for a
request nobody is listening to. Not a correctness bug — `dict.clear()` under the GIL will not
corrupt a concurrent read, the read just misses — and arguably no worse than today's
run-everything-anyway. Fixing it means decoupling the cache's lifetime from the generator's,
which is a separate design.

## Amended 2026-10-13: a spent Gemini day ends the run

The planner no longer degrades unconditionally. A 429 whose `QuotaFailure` names a per-day quota
(`agent/quota.py`) raises `DailyQuotaExhaustedError` from either node: the synthesizer calls the
same model on the same project, so a default plan could only gather data for a briefing nobody can
write. The route ends the stream on an `error` event with the cost guard's `daily_cap` body and
closes the guard until Gemini's reset, midnight Pacific time. Every other planner failure, a
per-minute 429 included, still falls back to `DEFAULT_TOOLS`. Truncation is unchanged: a spent day
after the first Delta is a truncated briefing like any other failure there.

## Amended 2026-12-17: the planner makes no LLM call

[ADR-0006](0006-drop-the-llm-planner.md) removed the planner's Gemini call, so the synthesizer is
the only LLM-calling node and the planner-side degradation above no longer exists. Truncation is
unchanged. A spent Gemini day is now found by the synthesizer before its first Delta and ends the
run exactly as above, after the tools have run rather than before them.

## Amended 2026-12-18: a 503 after prose restarts the briefing

On Gemini 3.5 Flash-Lite ([ADR-0007](0007-synthesize-with-flash-lite.md)) a 503 "high demand" came
part way through two briefings in three, and each went through when the reader asked again by
hand, spending one of their five an hour. The objection to retrying after the first Delta was that
a second stream would write the briefing again behind the prose already on screen. A
`briefing_reset` event answers it: the synthesizer yields a restart marker, writes
`briefing_reset` with `reason: "model_busy"`, and the page drops every Delta before it, painted or
not, before the second stream's arrive. It is the same single retry the 503 already had before the
first Delta, under the same rule: only while its wait still leaves a worthwhile read.

Truncation is otherwise unchanged. A 503 the retry cannot take after prose is still a Truncated
Briefing, and every other failure there still is too. The `briefing` event now carries
`reason: "model_busy"` when a 503 caused the truncation, and the error event before any prose
carries `code: "model_busy"`, so the page can say it is Google's overload and not our failure. Only
a 503 is named, because any other failure could as well be ours.
