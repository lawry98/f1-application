# SSE fixtures

Every `.sse` file here is **real bytes from the real FastAPI route**, not
hand-written approximations. Only the LangGraph agent was doubled when they were captured;
the router, the SSE encoder and the payload construction are production code.

That is the point of them: `lib/api.ts` discriminates on the SSE `event:` line and parses
`data:` payloads, so a fixture written by hand would drift from the backend silently and the
parser tests would keep passing against a format nobody serves.

Regenerate after any change to the SSE event set, event order, or payload shape:

```bash
cd backend && python scripts/dump_sse_fixtures.py
```

That script imports its step fixtures from `backend/tests/api/test_routes.py`, so the shape
here follows the backend suite rather than being maintained separately.

`cached.sse` is the clean run with `get_championship_standings` served from the result cache — the
shape of a repeat briefing for the same race — so the tool trace's cache marking is tested against
bytes the route really serves. Standings is the longest id that is ever cached, which is why it is
the one: a narrow-row test sees the worst case for a chip crowding the raw id.

`quota-exhausted.sse` is a run whose synthesizer — its only Gemini call — met Gemini's spent daily
quota: it ends after the tools, with no prose, on an `error` event with `code: "daily_cap"`, the
same body a refusal at admission sends.
Its guard runs on a fixed clock (`QUOTA_FIXTURE_NOW` in the script), so `retry_after_seconds` is
the same 75600 on every regeneration.

`restarted.sse` is a run Gemini cut off with a 503 part way through the prose: a `briefing_reset`
event with `reason: "model_busy"`, then the whole briefing written again, so the deltas before the
reset are not part of it. `truncated-model-busy.sse` is the same restart met by a second 503, a
truncated `briefing` carrying `reason: "model_busy"`. `model-busy.sse` is a 503 before any prose: it
ends on an `error` event with `code: "model_busy"`.

# Standings and calendar fixtures

`standings-2026.json`, `standings-2024.json` and `races-2026.json` are responses from the real
`/api/standings/{year}` and `/api/races/{year}` routes. They were captured on 2026-09-22 against
live OpenF1 and FastF1 — `standings-2024.json` again on 2026-09-23, once the drivers' table went
from one row per car number to one per driver, and both standings files again later that day, once
ties broke on the FIA's Grand Prix countback rather than a best finish that counted sprints (which
swapped Albon and Ricciardo in 2024 and Ocon and Alonso in 2026; 2026 was still after Round 14) —
and pretty-printed with `python3 -m json.tool`;
the values are untouched.

They are real for the same reason the `.sse` files are. The team-name join in `lib/standings.ts`
and the round join in `seasonStamp` both depend on how upstream _spells_ things: `Haas F1 Team`,
`Red Bull Racing`, and a 2026 calendar renumbered around two cancelled races. A hand-written
fixture would encode the spelling its author expected rather than the one served.

Unlike the `.sse` files, these are **snapshots of live data**. There is no generator script, and
re-capturing changes the numbers the tests pin:

- 2026, after Round 14 of 23 (the Spanish Grand Prix): 23 drivers, 11 constructors;
- 2024, final after 24 rounds: 24 drivers (Bearman once, on 7 points), with `Kick Sauber` and `RB`.

To re-capture, run the backend (`GOOGLE_API_KEY=unused` is enough, since neither route calls
Gemini), then:

```bash
curl -sf http://localhost:8000/api/standings/2026 | python3 -m json.tool > frontend/tests/fixtures/standings-2026.json
curl -sf http://localhost:8000/api/standings/2024 | python3 -m json.tool > frontend/tests/fixtures/standings-2024.json
curl -sf http://localhost:8000/api/races/2026 | python3 -m json.tool > frontend/tests/fixtures/races-2026.json
```

Both standings files were re-captured on 2026-11-23 to pick up `rounds` and each row's
`points_by_round`, with every other value checked identical to the files they replaced. 2026 was
held after Round 14 by calling `standings_with_progression(2026)` directly with
`standings_tools.date.today()` patched to 2026-09-23 — a plain `curl` that day would have served
the season as it stood that day and moved every number the tests pin.

`races-2026.json` was re-captured on 2026-09-28 to pick up `event_format` and `official_name`;
no existing value changed.

# Circuit winners fixture

`circuit-winners-it-1922.json` is the real `/api/circuits/it-1922/winners` response (Monza),
captured on the capture date (`date +%F`) against live FastF1 and pretty-printed with `python3 -m json.tool`. The
browser harness serves it for `/circuits/monza`; any other circuit id is unmocked and fails
closed. To re-capture, run the backend as above, then:

```bash
curl -sf http://localhost:8000/api/circuits/it-1922/winners | python3 -m json.tool > frontend/tests/fixtures/circuit-winners-it-1922.json
```

A cold call costs one FastF1 session load per season, about five seconds in all.

# Briefing check cases

`briefing-check-cases.json` is the one hand-written fixture here, on purpose: it is a set of
specifications, not a capture. Each case starts from a base example, swaps a sentence, and names
the checks it must fail and the sentences it must flag. `backend/tests/test_briefing_checks.py`
and `briefing-example-checks.test.ts` both run every case, which is what keeps the Python checker
and its TypeScript port in step. Add a case here, never to one side.
