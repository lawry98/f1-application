"""Tests for the LangGraph workflow nodes and the routing between them.

The LLM is replaced wholesale — every test that reaches the synthesizer monkeypatches
``agent.graph.llm`` or the real client's transport. No test here makes a network call.
"""

import json
import logging
import threading

import httpx
import pytest
from freezegun import freeze_time
from google.genai import _api_client as genai_api_client
from google.genai import errors as genai_errors
from langgraph.graph import END, StateGraph

from agent import graph as graph_module
from agent.budget import RunBudget
from agent.graph import (
    _invoke_tool,
    planner_node,
    resolver_node,
    should_continue_after_resolver,
    synthesizer_node,
    tool_executor_node,
)
from agent.prompts import BRIEFING_TOOLS
from agent.quota import DailyQuotaExhaustedError
from agent.state import AgentState
from config import BRIEFING_DEADLINE_SECONDS, SYNTHESIZER_MIN_READ_SECONDS
from tests.factories import (
    GEMINI_DAILY_QUOTA,
    FakeClock,
    gemini_quota_body,
    make_llm,
    make_race_info,
    make_state,
    make_tool,
)

AS_OF = "2025-05-01T00:00:00+00:00"

_GEMINI_STATUS = {429: "RESOURCE_EXHAUSTED", 500: "INTERNAL", 503: "UNAVAILABLE"}


def _gemini_error(code: int) -> dict:
    """Gemini's error body for an HTTP status."""
    return {"error": {"code": code, "message": "upstream failure", "status": _GEMINI_STATUS[code]}}


def _overloaded() -> genai_errors.ServerError:
    """The error google-genai raises for a 503 "high demand" answer."""
    return genai_errors.ServerError(503, _gemini_error(503))


@pytest.fixture
def fake_llm(monkeypatch):
    """Install a fake LLM and hand back the installer so tests can set the response."""

    def _install(content: str = "[]", **kwargs):
        llm = make_llm(content=content, **kwargs)
        monkeypatch.setattr(graph_module, "llm", llm)
        return llm

    return _install


def run_synthesizer_streamed(
    state: dict | None = None, budget: RunBudget | None = None
) -> tuple[list[dict], dict]:
    """Run ``synthesizer_node`` inside a one-node graph, streamed with ``custom`` mode.

    This is how every test that reaches the node drives it. ``get_stream_writer()`` needs
    an ambient runnable context, so the node cannot be called on its own; a throwaway
    single-node graph is the smallest thing that provides one, and it exercises the writer
    exactly as the production graph does instead of doubling it.

    ``state`` defaults to a resolved race with one successful tool — enough to get past
    the node's no-data short circuit, which is all most of these tests need. ``budget``, if
    given, is handed to the node the way the route hands it one; without it the run has none.

    Returns the custom payloads in order, and the node's state update.
    """
    if state is None:
        state = make_state(
            race_info=make_race_info(),
            tool_results=[{"tool_name": "get_track_info", "success": True, "data": {"len": 3.3}}],
        )

    workflow = StateGraph(AgentState)
    workflow.add_node("synthesizer", synthesizer_node)
    workflow.set_entry_point("synthesizer")
    workflow.add_edge("synthesizer", END)

    config = {"configurable": {"budget": budget}} if budget is not None else None
    deltas: list[dict] = []
    update: dict = {}
    for mode, payload in workflow.compile().stream(
        state, config=config, stream_mode=["updates", "custom"]
    ):
        if mode == "custom":
            deltas.append(payload)
        else:
            update.update(payload.get("synthesizer", {}))

    return deltas, update


def run_tool_executor_streamed(state: dict) -> tuple[list[dict], dict]:
    """Run ``tool_executor_node`` inside a one-node graph, streamed with ``custom`` mode.

    Same reason as ``run_synthesizer_streamed`` above: the node calls
    ``get_stream_writer()``, which raises outside a runnable context, so it cannot be
    called on its own. Returns the custom payloads in the order they were written, and
    the node's state update.
    """
    workflow = StateGraph(AgentState)
    workflow.add_node("tool_executor", tool_executor_node)
    workflow.set_entry_point("tool_executor")
    workflow.add_edge("tool_executor", END)

    written: list[dict] = []
    update: dict = {}
    for mode, payload in workflow.compile().stream(state, stream_mode=["updates", "custom"]):
        if mode == "custom":
            written.append(payload)
        else:
            update.update(payload.get("tool_executor", {}))

    return written, update


# ── Routing ──────────────────────────────────────────────────────────────────


def test_resolver_error_routes_straight_to_end():
    """The invariant CLAUDE.md calls out: on resolution failure the graph skips everything.

    Planner, tools and synthesizer must not run. If a refactor turns this conditional
    edge into a plain edge, this is the test that catches it.
    """
    assert should_continue_after_resolver(make_state(current_step="error")) == END


@pytest.mark.parametrize("step", ["planning", "resolving", "gathering", "complete", ""])
def test_any_non_error_step_routes_to_the_planner(step):
    assert should_continue_after_resolver(make_state(current_step=step)) == "planner"


def test_routing_treats_a_missing_step_as_non_error():
    assert should_continue_after_resolver({}) == "planner"


def test_the_full_graph_ends_without_synthesising_when_resolution_fails(monkeypatch, fake_llm):
    """End-to-end proof of the same invariant, through the compiled graph.

    The LLM is set to raise: if the synthesizer were reached, this blows up instead of
    returning cleanly.
    """
    fake_llm(raises=AssertionError("LLM must not be reached after a resolution failure"))
    monkeypatch.setattr(
        graph_module, "resolve_next_race", lambda query: {"error": "No race found matching 'xyz'"}
    )

    result = graph_module.agent.invoke(make_state(race_query="xyz"))

    assert result["current_step"] == "error"
    assert result["race_info"] is None
    assert result["tool_results"] == []


# ── Resolver node ────────────────────────────────────────────────────────────


def test_resolver_maps_a_successful_lookup_into_race_info(monkeypatch):
    monkeypatch.setattr(graph_module, "resolve_next_race", lambda query: make_race_info())

    result = resolver_node(make_state(race_query="monaco"))

    assert result["current_step"] == "planning"
    assert result["race_info"] == make_race_info()


def test_resolver_passes_the_raw_query_through(monkeypatch):
    seen = []
    monkeypatch.setattr(
        graph_module,
        "resolve_next_race",
        lambda query: seen.append(query) or make_race_info(),
    )
    resolver_node(make_state(race_query="  Silverstone 2026 "))
    assert seen == ["  Silverstone 2026 "]


def test_resolver_smuggles_its_error_message_through_the_briefing_field(monkeypatch):
    """Pins current behaviour, which conflates two different things.

    ``briefing`` is the deliverable — the synthesised markdown a user reads. On failure
    the resolver reuses it as an error channel, and api/routes.py reads it back out as
    an HTTP 404 detail. One field, two meanings.

    The message is now passed through verbatim rather than prefixed with "Could not
    resolve race: ", which read redundantly against messages that already say what
    failed.

    Splitting them (an ``error`` field on AgentState) should flip this test and the
    matching one in tests/api/test_routes.py together, deliberately.
    """
    monkeypatch.setattr(graph_module, "resolve_next_race", lambda query: {"error": "no such race"})

    result = resolver_node(make_state(race_query="nope"))

    assert result["current_step"] == "error"
    assert result["race_info"] is None
    assert result["briefing"] == "no such race"


def test_resolver_keeps_the_detail_field_out_of_the_briefing(monkeypatch):
    """``detail`` is log-only. Only ``error`` is safe to put in front of a user."""
    monkeypatch.setattr(
        graph_module,
        "resolve_next_race",
        lambda query: {
            "error": "Could not load the 1998 season schedule.",
            "detail": "ConnectionError: fastf1 backend unreachable",
        },
    )

    result = resolver_node(make_state(race_query="monaco 1998"))

    assert result["current_step"] == "error"
    assert result["race_info"] is None
    assert result["briefing"] == "Could not load the 1998 season schedule."
    assert "ConnectionError" not in result["briefing"]


def test_resolver_handles_a_missing_query(monkeypatch):
    """An absent race_query becomes an empty string rather than raising a KeyError."""
    seen = []
    monkeypatch.setattr(
        graph_module,
        "resolve_next_race",
        lambda query: seen.append(query) or {"error": "empty query"},
    )
    result = resolver_node({})
    assert seen == [""]
    assert result["current_step"] == "error"


# ── Planner node ─────────────────────────────────────────────────────────────


def test_an_upcoming_race_is_planned_with_every_briefing_tool():
    result = planner_node(make_state(race_info=make_race_info()))

    assert result == {"tasks": BRIEFING_TOOLS, "current_step": "gathering"}


PAST = {"is_upcoming": False, "as_of": "2026-06-05T11:30:00+00:00"}


def test_a_past_race_plans_no_weather_or_news():
    """A forecast for a weekend that has been run, or today's news about it, would reach past
    the briefing's cutoff. The plan drops them before the plan is announced, so tool_plan,
    the trace and the synthesizer all see the same list."""
    result = planner_node(make_state(race_info=make_race_info(**PAST)))

    assert result["tasks"] == [
        tool for tool in BRIEFING_TOOLS if tool not in {"get_race_weather", "search_f1_news"}
    ]
    assert "get_championship_standings" in result["tasks"]


def test_the_plan_names_each_tool_once():
    """A repeat would run the tool twice — a wasted, sometimes paid, call — and collide two
    chips in the loading panel's footer, whose result lookup is keyed by tool name."""
    assert len(set(BRIEFING_TOOLS)) == len(BRIEFING_TOOLS)


def test_every_planned_tool_is_a_registered_tool():
    from agent.graph import all_tools

    assert set(BRIEFING_TOOLS) <= {tool.name for tool in all_tools}


# ── Tool argument dispatch ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("task_name", "expected_args"),
    [
        ("get_track_info", {"year": 2025, "round": 3, "track_id": "mc-1929"}),
        ("get_recent_top_finishers", {"as_of": AS_OF}),
        (
            "get_circuit_winners",
            {
                "circuit_name": "Circuit de Monaco",
                "location": "Monaco",
                "race_year": 2025,
                "as_of": AS_OF,
                "years_back": 3,
            },
        ),
        ("search_f1_news", {"query": "Monaco Grand Prix 2025", "max_results": 5}),
        (
            "get_race_weather",
            {"lat": 43.7367, "lon": 7.4258, "sessions": make_race_info()["sessions"]},
        ),
        ("get_driver_form", {"as_of": AS_OF, "num_races": 5}),
        ("get_recent_race_results", {"track_id": "mc-1929", "as_of": AS_OF}),
    ],
)
def test_each_tool_receives_arguments_derived_from_race_info(task_name, expected_args):
    """Pins the hand-written arg mapping — the part most likely to drift silently.

    Track info is *this* event, found by round; every result tool takes the cutoff instead
    of a year, so none of them can reach past it (ADR-0004). The circuit tools are keyed by
    the track, never by the Grand Prix's name.
    """
    tool = make_tool(task_name, result={"ok": True})
    _invoke_tool(tool, task_name, make_race_info())
    assert tool.calls == [expected_args]


def test_weather_for_a_race_with_no_circuit_file_has_no_coordinates_to_guess_from():
    """The tool turns this into a structured error. The geocoding it replaced guessed: a
    country missing from its map silently became "US"."""
    tool = make_tool("get_race_weather")

    _invoke_tool(tool, "get_race_weather", make_race_info(track_id=None))

    assert tool.calls[0]["lat"] is None
    assert tool.calls[0]["lon"] is None


def test_an_unreadable_coordinates_file_leaves_weather_without_coordinates(monkeypatch, tmp_path):
    """Building args must not raise: the tool reports the missing coordinates itself."""
    from tools import circuit_winners

    monkeypatch.setattr(circuit_winners, "CIRCUIT_COORDINATES_PATH", tmp_path / "absent.json")
    tool = make_tool("get_race_weather")

    _invoke_tool(tool, "get_race_weather", make_race_info())

    assert (tool.calls[0]["lat"], tool.calls[0]["lon"]) == (None, None)


def test_a_tool_returning_an_error_key_is_marked_unsuccessful():
    tool = make_tool("get_track_info", {"error": "nope"})
    result = _invoke_tool(tool, "get_track_info", make_race_info())
    assert result["success"] is False
    assert result["data"] == {"error": "nope"}


def test_a_raising_tool_is_caught_and_reported():
    """Tools are contracted never to raise; if one does anyway, the node absorbs it."""
    tool = make_tool("get_track_info", raises=ValueError("kaboom"))
    result = _invoke_tool(tool, "get_track_info", make_race_info())
    assert result["success"] is False
    assert "kaboom" in result["data"]["error"]


def test_an_unhandled_task_name_reports_a_missing_handler():
    result = _invoke_tool(make_tool("brand_new_tool"), "brand_new_tool", make_race_info())
    assert result["success"] is False
    assert result["data"] == {"error": "No handler for tool: brand_new_tool"}


# ── Tool result cache ────────────────────────────────────────────────────────


def test_a_cacheable_tool_is_invoked_once_across_repeat_calls():
    """The feature: the second briefing for the same race skips the fetch."""
    tool = make_tool("get_track_info", {"length_km": 3.3})

    first = _invoke_tool(tool, "get_track_info", make_race_info())
    second = _invoke_tool(tool, "get_track_info", make_race_info())

    assert len(tool.calls) == 1
    assert first["cached"] is False
    assert second["cached"] is True
    assert second["success"] is True
    assert second["data"] == {"length_km": 3.3}


@pytest.mark.parametrize(
    "task_name",
    [
        "get_track_info",
        "get_recent_top_finishers",
        "get_circuit_winners",
        "get_driver_form",
        "get_recent_race_results",
    ],
)
def test_every_historical_tool_is_cacheable(task_name):
    tool = make_tool(task_name, {"ok": True})
    _invoke_tool(tool, task_name, make_race_info())
    _invoke_tool(tool, task_name, make_race_info())
    assert len(tool.calls) == 1


@pytest.mark.parametrize("task_name", ["get_race_weather", "search_f1_news"])
def test_weather_and_news_are_never_cached(task_name):
    """A cache that serves yesterday's forecast is worse than no cache; news exists
    to be current. Neither tool ever reads or writes the cache."""
    tool = make_tool(task_name, {"ok": True})

    first = _invoke_tool(tool, task_name, make_race_info())
    second = _invoke_tool(tool, task_name, make_race_info())

    assert len(tool.calls) == 2
    assert first["cached"] is False
    assert second["cached"] is False


def test_an_error_result_is_not_cached():
    """Caching an error would turn one transient upstream failure into a
    persistently degraded briefing. Only successes are stored."""
    tool = make_tool("get_track_info", {"error": "FastF1 timeout"})

    _invoke_tool(tool, "get_track_info", make_race_info())
    second = _invoke_tool(tool, "get_track_info", make_race_info())

    assert len(tool.calls) == 2
    assert second["cached"] is False


def test_a_raising_tool_is_not_cached():
    """The exception path must not poison the cache either."""
    tool = make_tool("get_track_info", raises=ValueError("kaboom"))
    _invoke_tool(tool, "get_track_info", make_race_info())
    _invoke_tool(tool, "get_track_info", make_race_info())
    assert len(tool.calls) == 2


def test_a_failure_then_success_serves_the_success_from_cache():
    """The recovery story the error-not-cached rule exists for."""
    failing = make_tool("get_track_info", {"error": "down"})
    working = make_tool("get_track_info", {"length_km": 3.3})

    _invoke_tool(failing, "get_track_info", make_race_info())
    _invoke_tool(working, "get_track_info", make_race_info())
    third = _invoke_tool(make_tool("get_track_info"), "get_track_info", make_race_info())

    assert third["cached"] is True
    assert third["data"] == {"length_km": 3.3}


def test_cache_keys_distinguish_different_races():
    """Different args must not collide: Monaco's results are not Silverstone's."""
    tool = make_tool("get_recent_race_results", {"ok": True})

    _invoke_tool(tool, "get_recent_race_results", make_race_info())
    _invoke_tool(tool, "get_recent_race_results", make_race_info(track_id="gb-1948"))

    assert len(tool.calls) == 2


def test_cache_keys_distinguish_different_cutoffs():
    tool = make_tool("get_recent_top_finishers", {"ok": True})
    _invoke_tool(tool, "get_recent_top_finishers", make_race_info())
    _invoke_tool(
        tool, "get_recent_top_finishers", make_race_info(as_of="2023-07-07T11:30:00+00:00")
    )
    assert len(tool.calls) == 2


def test_clear_result_cache_forces_a_refetch():
    tool = make_tool("get_track_info", {"ok": True})
    _invoke_tool(tool, "get_track_info", make_race_info())
    graph_module.clear_result_cache()
    _invoke_tool(tool, "get_track_info", make_race_info())
    assert len(tool.calls) == 2


def test_a_fresh_result_is_marked_not_cached():
    result = _invoke_tool(make_tool("get_track_info"), "get_track_info", make_race_info())
    assert result["cached"] is False


def test_mutating_a_cache_hits_data_does_not_corrupt_later_hits():
    """The cache is cross-request and process-lifetime; a consumer that mutates
    ToolResult["data"] in place must not poison every later request."""
    tool = make_tool("get_track_info", {"length_km": 3.3, "corners": [1, 2, 3]})

    _invoke_tool(tool, "get_track_info", make_race_info())  # miss, populates the cache

    second_hit = _invoke_tool(tool, "get_track_info", make_race_info())
    assert second_hit["cached"] is True
    second_hit["data"]["length_km"] = 999
    second_hit["data"]["corners"].append(4)

    third_hit = _invoke_tool(tool, "get_track_info", make_race_info())
    assert third_hit["cached"] is True
    assert third_hit["data"] == {"length_km": 3.3, "corners": [1, 2, 3]}


def test_mutating_a_cache_miss_result_does_not_corrupt_later_hits():
    """Same defect, other side: the caller that populates the cache must not be able
    to corrupt it either by mutating the fresh result it was handed back."""
    tool = make_tool("get_track_info", {"length_km": 3.3, "corners": [1, 2, 3]})

    first_miss = _invoke_tool(tool, "get_track_info", make_race_info())
    assert first_miss["cached"] is False
    first_miss["data"]["length_km"] = 999
    first_miss["data"]["corners"].append(4)

    hit = _invoke_tool(tool, "get_track_info", make_race_info())
    assert hit["cached"] is True
    assert hit["data"] == {"length_km": 3.3, "corners": [1, 2, 3]}


CUTOFF_TOOLS = [
    "get_recent_top_finishers",
    "get_driver_form",
    "get_circuit_winners",
    "get_championship_standings",
]


@pytest.mark.parametrize("task_name", CUTOFF_TOOLS)
def test_an_upcoming_race_refetches_once_its_cutoff_rolls_to_a_new_day(task_name):
    """An upcoming race's ``as_of`` is the start of today, so the next day's briefing carries a
    new cutoff — and a new key. That is the whole expiry: "the most recent race" moves on the
    day a new one is held, and nothing but the cutoff needs to say so."""
    tool = make_tool(task_name, {"ok": True})

    _invoke_tool(tool, task_name, make_race_info(as_of="2026-08-04T00:00:00+00:00"))
    _invoke_tool(tool, task_name, make_race_info(as_of="2026-08-05T00:00:00+00:00"))

    assert len(tool.calls) == 2


@pytest.mark.parametrize("task_name", CUTOFF_TOOLS)
def test_one_cutoff_hits_the_cache_whatever_the_date(task_name):
    """A past race's ``as_of`` never changes, and what came before it cannot either — so its
    answers are not refetched just because the calendar moved on. The key has no date of its
    own; the cutoff is the date."""
    tool = make_tool(task_name, {"ok": True})
    past = make_race_info(is_upcoming=False, as_of="2026-06-05T11:30:00+00:00")

    with freeze_time("2026-08-04") as frozen:
        _invoke_tool(tool, task_name, past)
        frozen.tick(86400 * 30)
        _invoke_tool(tool, task_name, past)

    assert len(tool.calls) == 1


def test_an_argument_pure_tool_still_hits_the_cache_across_a_date_change():
    """``get_track_info`` is this event's calendar row and its circuit file — a pure function
    of its arguments, which carry no cutoff because nothing in them moves."""
    tool = make_tool("get_track_info", {"ok": True})

    with freeze_time("2026-08-04") as frozen:
        _invoke_tool(tool, "get_track_info", make_race_info())
        frozen.tick(86400)
        _invoke_tool(tool, "get_track_info", make_race_info())

    assert len(tool.calls) == 1


def test_cacheable_tool_names_all_exist_among_the_real_tools():
    """A tool rename must break this test rather than silently disable its caching."""
    real_tool_names = {t.name for t in graph_module.all_tools}
    assert real_tool_names >= graph_module.CACHEABLE_TOOLS


# ── Tool executor node ───────────────────────────────────────────────────────


def test_tool_executor_runs_every_planned_tool(monkeypatch):
    monkeypatch.setattr(
        graph_module,
        "all_tools",
        [make_tool("get_track_info", {"length": 3.3}), make_tool("search_f1_news", {"count": 2})],
    )

    _, result = run_tool_executor_streamed(
        make_state(race_info=make_race_info(), tasks=["get_track_info", "search_f1_news"])
    )

    assert result["current_step"] == "synthesizing"
    assert {tr["tool_name"] for tr in result["tool_results"]} == {
        "get_track_info",
        "search_f1_news",
    }
    assert all(tr["success"] for tr in result["tool_results"])


def test_tool_executor_reports_an_unknown_tool_without_running_anything(monkeypatch):
    """A plan naming a tool nobody registered gets an error result, not a crash."""
    monkeypatch.setattr(graph_module, "all_tools", [make_tool("get_track_info")])

    _, result = run_tool_executor_streamed(
        make_state(race_info=make_race_info(), tasks=["get_track_info", "get_vibes"])
    )

    by_name = {tr["tool_name"]: tr for tr in result["tool_results"]}
    assert by_name["get_vibes"]["success"] is False
    assert by_name["get_vibes"]["data"] == {"error": "Unknown tool: get_vibes"}
    assert by_name["get_track_info"]["success"] is True


def test_tool_executor_continues_past_a_failing_tool(monkeypatch):
    """Partial data is the design: one dead tool must not sink the other three."""
    monkeypatch.setattr(
        graph_module,
        "all_tools",
        [
            make_tool("get_track_info", {"length": 3.3}),
            make_tool("search_f1_news", raises=RuntimeError("boom")),
            make_tool("get_race_weather", {"error": "OPENWEATHER_API_KEY not configured"}),
        ],
    )

    _, result = run_tool_executor_streamed(
        make_state(
            race_info=make_race_info(),
            tasks=["get_track_info", "search_f1_news", "get_race_weather"],
        )
    )

    by_name = {tr["tool_name"]: tr["success"] for tr in result["tool_results"]}
    assert by_name == {"get_track_info": True, "search_f1_news": False, "get_race_weather": False}
    assert result["current_step"] == "synthesizing"


def test_tool_executor_with_no_tasks_produces_no_results(monkeypatch):
    monkeypatch.setattr(graph_module, "all_tools", [make_tool("get_track_info")])
    _, result = run_tool_executor_streamed(make_state(race_info=make_race_info(), tasks=[]))
    assert result["tool_results"] == []
    assert result["current_step"] == "synthesizing"


def test_tool_executor_writes_one_event_per_tool_as_it_completes(monkeypatch):
    """The write is why the gathering stage can report progress at all.

    Results are collected with ``as_completed``, so this is the only place a result exists
    before the node returns. Without the write, the transport cannot emit anything until
    every tool has finished — which was a 14.7-second silence on a real run.
    """
    monkeypatch.setattr(
        graph_module,
        "all_tools",
        [make_tool("get_track_info", {"length": 3.3}), make_tool("search_f1_news", {"count": 2})],
    )

    written, result = run_tool_executor_streamed(
        make_state(race_info=make_race_info(), tasks=["get_track_info", "search_f1_news"])
    )

    assert [w["kind"] for w in written] == ["tool_result", "tool_result"]
    assert {(w["tool"], w["success"]) for w in written} == {
        ("get_track_info", True),
        ("search_f1_news", True),
    }
    # The state update is unchanged — the write is additional, not a replacement.
    assert len(result["tool_results"]) == 2


def test_tool_executor_writes_a_failing_tool_as_unsuccessful(monkeypatch):
    monkeypatch.setattr(
        graph_module,
        "all_tools",
        [make_tool("search_f1_news", {"error": "no key"})],
    )

    written, _ = run_tool_executor_streamed(
        make_state(race_info=make_race_info(), tasks=["search_f1_news"])
    )

    assert written == [
        {"kind": "tool_result", "tool": "search_f1_news", "success": False, "cached": False}
    ]


def test_tool_executor_writes_an_unknown_tool_it_never_ran(monkeypatch):
    """The unknown-tool path appends before the pool, so it is easy to write past."""
    monkeypatch.setattr(graph_module, "all_tools", [])

    written, result = run_tool_executor_streamed(
        make_state(race_info=make_race_info(), tasks=["get_tyre_compounds"])
    )

    assert written == [
        {"kind": "tool_result", "tool": "get_tyre_compounds", "success": False, "cached": False}
    ]
    assert result["tool_results"][0]["success"] is False


def test_tool_executor_with_no_tasks_writes_nothing(monkeypatch):
    monkeypatch.setattr(graph_module, "all_tools", [])

    written, result = run_tool_executor_streamed(make_state(race_info=make_race_info(), tasks=[]))

    assert written == []
    assert result["tool_results"] == []


def test_tool_executor_writes_a_cache_hit_as_cached(monkeypatch):
    """The wire must distinguish a served-from-cache chip from a live fetch —
    that honesty is the whole reason the field exists (spec decision 5)."""
    tool = make_tool("get_track_info", {"length_km": 3.3})
    monkeypatch.setattr(graph_module, "all_tools", [tool])
    state = make_state(race_info=make_race_info(), tasks=["get_track_info"])

    first_written, _ = run_tool_executor_streamed(state)
    second_written, _ = run_tool_executor_streamed(state)

    assert len(tool.calls) == 1
    assert first_written == [
        {"kind": "tool_result", "tool": "get_track_info", "success": True, "cached": False}
    ]
    assert second_written == [
        {"kind": "tool_result", "tool": "get_track_info", "success": True, "cached": True}
    ]


# ── Synthesizer node ─────────────────────────────────────────────────────────


def test_synthesizer_returns_the_llm_output_as_the_briefing(fake_llm):
    fake_llm("## Monaco Grand Prix\n\nTight, slow, unforgiving.")

    _, update = run_synthesizer_streamed()

    assert update["briefing"].startswith("## Monaco Grand Prix")
    assert update["current_step"] == "complete"


def test_synthesizer_short_circuits_without_tool_results(fake_llm):
    """No data means no API call — the node bails before reaching the LLM."""
    llm = fake_llm("should not be used")

    _, update = run_synthesizer_streamed(make_state(race_info=make_race_info(), tool_results=[]))

    assert update["briefing"] == "No data available to generate briefing"
    assert update["current_step"] == "complete"
    assert llm.calls == []


def test_synthesizer_includes_failed_tools_in_the_prompt(fake_llm):
    """Failures are handed to the LLM too, so it can say what it could not find out."""
    llm = fake_llm("briefing")

    run_synthesizer_streamed(
        make_state(
            race_info=make_race_info(),
            tool_results=[
                {"tool_name": "get_race_weather", "success": False, "data": {"error": "no key"}}
            ],
        )
    )

    system_prompt = llm.calls[0][0].content
    assert "get_race_weather" in system_prompt
    assert "no key" in system_prompt


def test_synthesizer_writes_one_delta_per_chunk(fake_llm):
    """Deltas are how the prose reaches the reader while it is still being written.

    Exactly one write per chunk, in order, tagged with the ``kind`` the transport
    switches on. Appending every Delta reconstructs the Briefing — the reconciliation
    guarantee the terminal ``briefing`` event exists to check.
    """
    fake_llm(chunks=["## Mon", "aco\n\n", "Tight."])

    deltas, update = run_synthesizer_streamed()

    assert deltas == [
        {"kind": "briefing_delta", "content": "## Mon"},
        {"kind": "briefing_delta", "content": "aco\n\n"},
        {"kind": "briefing_delta", "content": "Tight."},
    ]
    assert update["briefing"] == "## Monaco\n\nTight."


def test_a_complete_synthesis_is_not_truncated(fake_llm):
    fake_llm(chunks=["all ", "of it"])

    _, update = run_synthesizer_streamed()

    assert update["briefing"] == "all of it"
    assert update["briefing_truncated"] is False


def test_synthesizer_returns_partial_prose_when_the_stream_dies_mid_iteration(fake_llm):
    """The synthesizer has no fallback prose, so it can only degrade once the stream has
    produced some. See ADR-0002.
    """
    fake_llm(chunks=["## Monaco\n\n", "Tight, slow, ", "unforgiv"], stream_raises_after=2)

    deltas, update = run_synthesizer_streamed()

    assert update["briefing"] == "## Monaco\n\nTight, slow, "
    assert update["briefing_truncated"] is True
    assert [d["content"] for d in deltas] == ["## Monaco\n\n", "Tight, slow, "]


def test_a_truncated_synthesis_still_reports_the_run_complete(fake_llm):
    """Truncation is a property of the Briefing, not a phase of the pipeline.

    The pipeline reached the end either way, so the Step stays ``complete`` and ``error``
    keeps meaning exactly "Resolution failed".
    """
    fake_llm(chunks=["some prose"], stream_raises_after=1)

    _, update = run_synthesizer_streamed()

    assert update["current_step"] == "complete"
    assert update["briefing_truncated"] is True


def test_synthesizer_propagates_a_failure_before_any_prose_exists(fake_llm):
    """The ≥1 Delta rule: no prose is not a Truncated Briefing, it is no Briefing.

    There is nothing to degrade to, so the exception travels and the run surfaces as an
    error rather than delivering an empty Briefing marked unfinished.
    """
    fake_llm(chunks=["never reached"], stream_raises_after=0)

    with pytest.raises(RuntimeError, match="stream died mid-iteration"):
        run_synthesizer_streamed()


def test_a_failure_after_prose_that_is_not_a_503_is_truncation_put_down_to_nothing(fake_llm):
    """Only Gemini's 503 "high demand" is restarted and named to the reader: anything else part
    way through is ADR-0002's truncation, as it always was."""
    llm = fake_llm(chunks=["Lights ", "out"], stream_raises_after=1)

    writes, update = run_synthesizer_streamed()

    assert len(llm.calls) == 1
    assert [w["kind"] for w in writes] == ["briefing_delta"]
    assert update["briefing"] == "Lights "
    assert update["briefing_truncated"] is True
    assert update.get("briefing_truncated_by") is None


def test_chunks_that_carried_no_prose_do_not_count_as_a_truncated_briefing(fake_llm):
    """The ≥1 Delta rule is about prose, not chunk count.

    Gemini emits metadata-only chunks whose ``.text`` is empty. Counting those as prose
    would return an empty briefing marked truncated, which the transport then drops on
    its ``if briefing:`` guard — ending the stream with no ``briefing``, no ``complete``
    and no ``error``, leaving the client waiting on a stream that is already over.
    """
    fake_llm(chunks=["", ""], stream_raises_after=2)

    with pytest.raises(RuntimeError, match="stream died mid-iteration"):
        run_synthesizer_streamed()


def test_the_llm_client_is_built_with_a_timeout_and_a_bounded_attempt_count():
    """The library defaults are ``timeout=None`` and six attempts, so an unanswered call held
    a worker thread forever and a flaky one was paid for six times. ``max_retries`` is the
    SDK's *attempt* count, first request included — see the note in config.py.
    """
    from config import LLM_MAX_ATTEMPTS

    assert graph_module.llm.timeout == BRIEFING_DEADLINE_SECONDS
    assert graph_module.llm.max_retries == LLM_MAX_ATTEMPTS == 1


_GEMINI_REPLY = {
    "candidates": [
        {"content": {"role": "model", "parts": [{"text": "[]"}]}, "finishReason": "STOP"}
    ]
}

# A stream that writes some prose and then answers 503, the way Gemini's "high demand" cut
# Flash-Lite off 3 and 13 chunks in on 2026-12-18. google-genai raises the error chunk as a
# ServerError from inside the stream, after the prose before it has been handed out.
MID_STREAM_503 = "503 after prose"
_PROSE_BEFORE_THE_503 = "Lights "


def _serve_gemini(
    monkeypatch, *failures: int | dict | str | type[Exception]
) -> list[httpx.Request]:
    """Answer the real client's requests in process, and keep each one as it left the SDK.

    The first ``len(failures)`` requests fail in order — a status gets Gemini's error body, a
    body is served at its own code, an httpx exception class is raised as the transport would,
    and ``MID_STREAM_503`` streams some prose before its 503 — and every later one succeeds: ``streamGenerateContent`` gets one reply as one server-sent
    event, and anything else the same reply as JSON. Driving the nodes rather than the client
    is the point: it pins what each call site passes, which the client's constructor kwargs say
    nothing about. Both backoffs between attempts, the SDK's and the synthesizer's own, are
    zeroed, so a retried call costs no real sleep.
    """
    sent: list[httpx.Request] = []

    def gemini(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) <= len(failures):
            failure = failures[len(sent) - 1]
            if failure == MID_STREAM_503:
                part = {"text": _PROSE_BEFORE_THE_503}
                prose = {"candidates": [{"content": {"role": "model", "parts": [part]}}]}
                return httpx.Response(
                    200,
                    text=f"data: {json.dumps(prose)}\n\ndata: {json.dumps(_gemini_error(503))}\n\n",
                )
            if isinstance(failure, int):
                return httpx.Response(failure, json=_gemini_error(failure))
            if isinstance(failure, dict):
                return httpx.Response(failure["error"]["code"], json=failure)
            raise failure("no reply", request=request)
        if request.url.path.endswith(":streamGenerateContent"):
            return httpx.Response(200, text=f"data: {json.dumps(_GEMINI_REPLY)}\n\n")
        return httpx.Response(200, json=_GEMINI_REPLY)

    monkeypatch.setattr(
        graph_module.llm.client._api_client,
        "_httpx_client",
        httpx.Client(transport=httpx.MockTransport(gemini)),
    )
    retry_args = genai_api_client.retry_args
    monkeypatch.setattr(
        genai_api_client,
        "retry_args",
        lambda options: {**retry_args(options), "wait": lambda _retry_state: 0},
    )
    monkeypatch.setattr(graph_module, "SYNTHESIZER_RETRY_WAIT_SECONDS", 0)
    return sent


def _synthesize() -> None:
    run_synthesizer_streamed()


def test_the_planner_never_asks_gemini(monkeypatch):
    """It used to, once per briefing, to pick tool names off a list. On 2026-12-17 Gemini took
    25s and more to a first byte, even for a 7-token prompt, so both of its 15s attempts timed
    out in every run and it fell back to this same list 31s in, leaving the synthesizer too
    little of the deadline. Through the real client, so a call from anywhere in it is seen."""
    sent = _serve_gemini(monkeypatch)

    planner_node(make_state(race_info=make_race_info()))

    assert sent == []


def test_the_synthesizer_gives_gemini_the_runs_deadline_and_reads_for_as_long(monkeypatch):
    """google-genai sends ``X-Server-Timeout: ceil(timeout)`` unless one is already set, and
    Gemini holds the whole request to it, a stream included: with only ``timeout=15`` it ended
    every synthesis with ``504 DEADLINE_EXCEEDED`` 15.0s in, mid-briefing. A run handed no
    budget reads for the deadline too, never for ever. Read off the request as it leaves the SDK.
    """
    sent = _serve_gemini(monkeypatch)

    _synthesize()

    [request] = sent
    # Exactly one: the SDK checks for the header case-sensitively, so a differently cased key
    # would go out alongside its own. A call-time timeout must not bring the SDK's back either.
    assert request.headers.get_list("x-server-timeout") == [str(BRIEFING_DEADLINE_SECONDS)]
    assert request.extensions["timeout"]["read"] == BRIEFING_DEADLINE_SECONDS


def test_the_synthesizer_reads_for_whatever_is_left_of_the_run(monkeypatch):
    """The per-read timeout is the wait for the first byte, which is the model's thinking time.
    A fixed 30s gave up on runs with most of their deadline still to spend: Gemini's first
    chunk took 26.8s in one run on 2026-12-17 and over 30s in the one before. As sent, because
    the SDK turns the kwarg into milliseconds and back."""
    clock = FakeClock(1_000.0)
    budget = RunBudget(cancel=threading.Event(), deadline=clock() + 90, clock=clock)
    clock.advance(12.5)
    sent = _serve_gemini(monkeypatch)

    run_synthesizer_streamed(budget=budget)

    [request] = sent
    assert request.extensions["timeout"]["read"] == 77.5
    assert request.headers.get_list("x-server-timeout") == [str(BRIEFING_DEADLINE_SECONDS)]


def test_a_read_with_under_a_millisecond_left_still_has_a_timeout(monkeypatch):
    """langchain sends the timeout as whole milliseconds and google-genai reads 0 as no timeout
    at all, so a run with under a millisecond left would otherwise wait on Gemini for ever."""
    clock = FakeClock(1_000.0)
    budget = RunBudget(cancel=threading.Event(), deadline=clock() + 90, clock=clock)
    clock.advance(90 - 0.0004)
    sent = _serve_gemini(monkeypatch)

    run_synthesizer_streamed(budget=budget)

    [request] = sent
    assert request.extensions["timeout"]["read"] is not None
    assert request.extensions["timeout"]["read"] > 0


def test_the_synthesizer_retries_a_503_before_its_first_chunk(monkeypatch):
    """A 503 "high demand" answers in seconds, so a run with time left can afford to ask
    again — measured 2026-10-02, one ended on the error event 4.2s into its only attempt."""
    sent = _serve_gemini(monkeypatch, 503)

    _, update = run_synthesizer_streamed()

    assert len(sent) == 2
    assert update["briefing"] == "[]"
    assert update["briefing_truncated"] is False


def test_the_synthesizer_retries_a_503_only_once(monkeypatch):
    sent = _serve_gemini(monkeypatch, 503, 503, 503)

    with pytest.raises(genai_errors.ServerError):
        _synthesize()

    assert len(sent) == 2


def test_a_503_after_prose_starts_the_briefing_again_and_says_so_first(monkeypatch):
    """Flash-Lite answered 503 "high demand" part way through two briefings in three on
    2026-12-18; both were served truncated, and both went through when the reader asked again.
    With time left the run asks again itself. The reset goes out before the second stream's
    prose, so the reader's page drops the first attempt rather than writing the second below
    it, and the briefing is the second attempt alone."""
    sent = _serve_gemini(monkeypatch, MID_STREAM_503)

    writes, update = run_synthesizer_streamed()

    assert len(sent) == 2
    # The SDK's last chunk carries only metadata, so its delta is empty.
    assert [w for w in writes if w.get("content") != ""] == [
        {"kind": "briefing_delta", "content": _PROSE_BEFORE_THE_503},
        {"kind": "briefing_reset", "reason": "model_busy"},
        {"kind": "briefing_delta", "content": "[]"},
    ]
    assert update["briefing"] == "[]"
    assert update["briefing_truncated"] is False


def test_a_second_503_after_prose_is_truncation_put_down_to_gemini(monkeypatch):
    """One restart a run, like the retry before the first chunk: a third request would most
    likely meet the same overload and spend another of the day's few."""
    sent = _serve_gemini(monkeypatch, MID_STREAM_503, MID_STREAM_503)

    writes, update = run_synthesizer_streamed()

    assert len(sent) == 2
    assert [w["kind"] for w in writes if w.get("content") != ""] == [
        "briefing_delta",
        "briefing_reset",
        "briefing_delta",
    ]
    assert update["briefing"] == _PROSE_BEFORE_THE_503
    assert update["briefing_truncated"] is True
    assert update["briefing_truncated_by"] == "model_busy"


def test_a_503_after_prose_with_too_little_left_keeps_the_prose_and_names_gemini(monkeypatch):
    """The restart is held to the retry's rule: only while the wait still leaves a worthwhile
    read. Without one the reader keeps the prose they have, truncated, never a reset onto
    nothing."""
    clock = FakeClock(1_000.0)
    budget = RunBudget(cancel=threading.Event(), deadline=clock() + 90, clock=clock)
    sent = _serve_gemini(monkeypatch, MID_STREAM_503)
    clock.advance(90 - SYNTHESIZER_MIN_READ_SECONDS + 1)

    writes, update = run_synthesizer_streamed(budget=budget)

    assert len(sent) == 1
    assert [w["kind"] for w in writes] == ["briefing_delta"]
    assert update["briefing"] == _PROSE_BEFORE_THE_503
    assert update["briefing_truncated"] is True
    assert update["briefing_truncated_by"] == "model_busy"


@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        # A timed-out read has already waited out the rest of the run, so there is no time
        # left to ask again. This is also why the SDK makes one attempt: its retry repeats a
        # ReadTimeout whatever status codes it is given.
        (httpx.ReadTimeout, httpx.ReadTimeout),
        # The free tier's daily quota: asking again only spends more of it.
        (429, genai_errors.ClientError),
        # Any other 5xx: only a 503 has been seen to be a fast, passing overload.
        (500, genai_errors.ServerError),
    ],
    ids=["read-timeout", "429", "500"],
)
def test_the_synthesizer_retries_nothing_but_a_503(monkeypatch, failure, raised):
    sent = _serve_gemini(monkeypatch, failure, failure)

    with pytest.raises(raised):
        _synthesize()

    assert len(sent) == 1


SPENT_DAY = gemini_quota_body(GEMINI_DAILY_QUOTA)
# 2026-09-30 10:00 UTC is 03:00 in Los Angeles: Gemini's day comes back at 07:00 UTC tomorrow.
SPENT_AT = "2026-09-30 10:00:00"
RESETS_AT = 1_790_838_000.0  # 2026-10-01 07:00:00 UTC


def test_a_spent_day_before_the_first_chunk_ends_the_synthesis_as_a_spent_day(monkeypatch):
    sent = _serve_gemini(monkeypatch, SPENT_DAY, SPENT_DAY)

    with freeze_time(SPENT_AT), pytest.raises(DailyQuotaExhaustedError) as raised:
        _synthesize()

    assert raised.value.resets_at == RESETS_AT
    assert len(sent) == 1


def test_a_spent_day_after_the_first_chunk_is_truncation_not_a_spent_day(fake_llm):
    """Prose is on screen, so ADR-0002 serves it truncated whatever the failure. The guard is
    left open: the next run's synthesizer meets the spent day before any prose and closes it."""
    fake_llm(
        chunks=["Lights ", "out"],
        stream_raises_after=1,
        stream_error=genai_errors.ClientError(429, SPENT_DAY),
    )

    _, update = run_synthesizer_streamed()

    assert update["briefing"] == "Lights "
    assert update["briefing_truncated"] is True


def test_a_spent_day_leaves_the_compiled_graph_as_itself(monkeypatch):
    """The synthesizer is the run's only Gemini call, so it is where a spent day is found: the
    tools have run by then, but only on the one run that finds it, because the route then
    closes the guard until Gemini's day comes back."""
    tool = make_tool("get_track_info")
    monkeypatch.setattr(graph_module, "all_tools", [tool])
    monkeypatch.setattr(graph_module, "resolve_next_race", lambda query: make_race_info())
    sent = _serve_gemini(monkeypatch, SPENT_DAY)

    with pytest.raises(DailyQuotaExhaustedError):
        graph_module.agent.invoke(make_state(race_query="monaco"))

    assert len(tool.calls) == 1
    assert len(sent) == 1


def test_the_synthesizer_keeps_geminis_default_thinking(monkeypatch):
    """It writes the prose, so it does not trade thinking for speed. Asserted as sent: an
    absent ``thinkingConfig`` is the model's default."""
    sent = _serve_gemini(monkeypatch)

    _synthesize()

    [request] = sent
    generation_config = json.loads(request.content).get("generationConfig", {})
    assert generation_config.get("thinkingConfig") is None


def test_standings_is_a_registered_tool():
    from agent.graph import all_tools

    assert "get_championship_standings" in {tool.name for tool in all_tools}


def test_standings_is_in_the_plan():
    """The synthesizer prompt asks for a Championship Context section unconditionally."""
    assert "get_championship_standings" in BRIEFING_TOOLS


def test_driver_form_is_in_the_plan():
    """The Form Guide is written in every briefing, so the plan needs its data."""
    assert "get_driver_form" in BRIEFING_TOOLS


def test_standings_is_invoked_with_the_current_year():
    """From round 2 of a season onward, "current standings" means the season under way,
    as of the briefing's cutoff. Only before round 1 has run does the current season have
    nothing to report — see the retry test below for that case.
    """
    from agent.graph import _invoke_tool
    from tests.factories import make_race_info, make_tool

    fake = make_tool("get_championship_standings", {"drivers": []})
    race_info = make_race_info(year=2026, as_of="2026-09-30T00:00:00+00:00")

    _invoke_tool(fake, "get_championship_standings", race_info)

    assert fake.calls == [{"year": 2026, "as_of": "2026-09-30T00:00:00+00:00"}]


def test_standings_retries_with_the_previous_season_when_this_one_has_not_started():
    """Pre-season, `get_championship_standings` reports `reason=SEASON_NOT_STARTED`
    alongside its error. A briefing should still get last year's final classification
    rather than nothing, so the year - 1 retry must fire on that structural marker.
    """
    from agent.graph import _invoke_tool
    from tools.standings_tools import SEASON_NOT_STARTED

    class _RetryingTool:
        name = "get_championship_standings"

        def __init__(self) -> None:
            self.calls: list[dict] = []

        def invoke(self, args: dict) -> dict:
            self.calls.append(args)
            if args["year"] == 2026:
                return {
                    "error": "No completed races found for 2026 season yet",
                    "reason": SEASON_NOT_STARTED,
                }
            return {"year": 2025, "drivers": [{"driver_code": "NOR"}]}

    fake = _RetryingTool()
    race_info = make_race_info(year=2026, as_of="2026-03-06T01:30:00+00:00")

    result = _invoke_tool(fake, "get_championship_standings", race_info)

    # The same cutoff both times: the previous season as it stood then, which is its final table.
    assert fake.calls == [
        {"year": 2026, "as_of": "2026-03-06T01:30:00+00:00"},
        {"year": 2025, "as_of": "2026-03-06T01:30:00+00:00"},
    ]
    assert result["success"] is True
    assert result["data"]["year"] == 2025


def test_standings_does_not_retry_on_a_transport_failure():
    """A transient failure (e.g. an HTTP 429) carries no `reason` key, so it must not
    trigger the previous-season retry — substituting last season's final table for a
    briefing that asked for current standings is worse than serving the error, which the
    synthesizer already knows how to omit.
    """
    from agent.graph import _invoke_tool

    class _FailingTool:
        name = "get_championship_standings"

        def __init__(self) -> None:
            self.calls: list[dict] = []

        def invoke(self, args: dict) -> dict:
            self.calls.append(args)
            return {"error": "Failed to get championship standings: HTTP 429"}

    fake = _FailingTool()
    race_info = make_race_info(year=2026, as_of="2026-09-30T00:00:00+00:00")

    result = _invoke_tool(fake, "get_championship_standings", race_info)

    assert fake.calls == [{"year": 2026, "as_of": "2026-09-30T00:00:00+00:00"}]
    assert result["success"] is False
    assert result["data"]["error"] == "Failed to get championship standings: HTTP 429"


# ── Race context in the prompts ──────────────────────────────────────────────
#
# The Sakhir defect's last link: the synthesizer was handed "Generate briefing for Bahrain
# Grand Prix 2026" and the tool payloads, and nothing else, so it described the venue the name
# made it think of. Both prompts now carry the resolved race as an authoritative block.

SEPANG = make_race_info(
    name="Bahrain Grand Prix",
    year=2026,
    round=16,
    track_id="my-1999",
    circuit_name="Sepang International Circuit",
    circuit_length_m=5543,
    location="Kuala Lumpur",
    country="Bahrain",
    date="2026-10-04 00:00:00",
    is_upcoming=True,
    as_of="2026-09-30T00:00:00+00:00",
    sessions=[
        {"name": "Practice 1", "start": "2026-10-02T04:30:00+00:00"},
        {"name": "Race", "start": "2026-10-04T07:00:00+00:00"},
    ],
)

SECTIONS = [
    "## Track Profile",
    "## Championship Context",
    "## Form Guide",
    "## Key Storylines",
    "## Weather Watch",
    "## Predictions",
]


def _synthesizer_prompt(fake_llm, race_info) -> tuple[str, str]:
    llm = fake_llm("briefing")
    run_synthesizer_streamed(
        make_state(
            race_info=race_info,
            tool_results=[{"tool_name": "get_track_info", "success": True, "data": {}}],
        )
    )
    system, human = llm.calls[0]
    return system.content, human.content


@freeze_time("2026-09-30T09:00:00")
def test_the_synthesizer_is_told_the_circuit_the_race_is_actually_at(fake_llm):
    system, human = _synthesizer_prompt(fake_llm, SEPANG)

    assert "Grand Prix: Bahrain Grand Prix 2026, round 16" in system
    assert "Circuit: Sepang International Circuit (5.543 km)" in system
    assert "Location: Kuala Lumpur (calendar country: Bahrain)" in system
    assert "Practice 1 2026-10-02 04:30 UTC" in system
    assert "Race 2026-10-04 07:00 UTC" in system
    assert "Status: upcoming" in system
    assert "Briefing as of: 2026-09-30 00:00 UTC" in system
    assert "Today: 2026-09-30" in system
    assert "Sepang International Circuit" in human


@freeze_time("2026-09-30T09:00:00")
def test_the_synthesizer_is_told_a_past_race_is_briefed_from_before_its_weekend(fake_llm):
    past = make_race_info(is_upcoming=False, as_of="2026-06-05T11:30:00+00:00")

    system, _ = _synthesizer_prompt(fake_llm, past)

    assert "Status: already run — pre-race briefing as of its first session" in system
    assert "Briefing as of: 2026-06-05 11:30 UTC" in system
    assert "Not gathered for a race that has been run: weather forecast, news" in system


@freeze_time("2026-09-30T09:00:00")
def test_weather_watch_says_what_to_write_when_a_past_race_gathered_no_weather(fake_llm):
    """A past race runs no weather tool, so the tool's own statuses never reach the prompt.
    With only those two cases spelled out, Flash-Lite wrote Abu Dhabi 2026 up as "not in the
    forecast yet (available from 2026-12-04)" — its as-of date passed off as available_from.
    The section has to name the race context's own words for that case."""
    from agent.prompts import SYNTHESIZER_PROMPT

    weather_watch = SYNTHESIZER_PROMPT.split("## Weather Watch")[1].split("## Predictions")[0]
    system, _ = _synthesizer_prompt(fake_llm, make_race_info(is_upcoming=False))

    assert '"Not gathered"' in weather_watch
    assert "- Not gathered for a race that has been run: weather forecast" in system


@freeze_time("2026-09-30T09:00:00")
def test_a_track_with_no_circuit_file_is_named_as_unknown_not_guessed(fake_llm):
    system, _ = _synthesizer_prompt(
        fake_llm, make_race_info(track_id=None, circuit_name=None, circuit_length_m=None)
    )

    assert "Circuit: not in this app's circuit data — do not name one" in system


def test_the_synthesizer_keeps_its_six_sections_in_order():
    """The structure is a contract with the reader and the frontend's card; the new rules are
    additions around it, never a change to it."""
    from agent.prompts import SYNTHESIZER_PROMPT

    positions = [SYNTHESIZER_PROMPT.index(section) for section in SECTIONS]
    assert positions == sorted(positions)


def test_a_failed_tool_logs_its_error(caplog):
    """A tool fails by returning ``{"error": ...}``, not by raising, so the
    ``logger.exception`` in ``_invoke_tool`` never sees it. Standings failed in every
    briefing measured on 2026-09-30 and nothing in the log said why.
    """
    error = "Failed to get championship standings: OpenF1 session_result returned HTTP 429"
    fake = make_tool("get_championship_standings", {"error": error})

    with caplog.at_level(logging.WARNING, logger="agent.graph"):
        result = _invoke_tool(fake, "get_championship_standings", make_race_info())

    assert result["success"] is False
    assert "Tool 'get_championship_standings' failed" in caplog.text
    assert error in caplog.text


def test_a_recovered_pre_season_miss_is_not_logged_as_a_failure(caplog):
    """The pre-season miss is an answer the previous-season retry handles; only the
    final outcome is worth a warning.
    """
    from tools.standings_tools import SEASON_NOT_STARTED

    class _PreSeasonTool:
        name = "get_championship_standings"

        def invoke(self, args: dict) -> dict:
            if args["year"] == 2026:
                return {"error": "No completed races yet", "reason": SEASON_NOT_STARTED}
            return {"year": 2025, "drivers": []}

    race_info = make_race_info(year=2026, as_of="2026-03-06T01:30:00+00:00")

    with caplog.at_level(logging.WARNING, logger="agent.graph"):
        result = _invoke_tool(_PreSeasonTool(), "get_championship_standings", race_info)

    assert result["success"] is True
    assert caplog.text == ""
