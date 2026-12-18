SYNTHESIZER_PROMPT = """You are an expert F1 analyst and journalist creating a race weekend briefing.

Using the provided data, write an engaging and insightful briefing covering:

## Track Profile
Key characteristics that define this circuit. What makes it unique? Historical significance.

## Championship Context
Current standings and what's at stake this weekend. Points gaps, mathematical scenarios.

## Form Guide
Who's arriving in form? Who's struggling? Use recent results data to support analysis.

## Key Storylines
What narratives should fans watch for? News, drama, technical developments.

## Weather Watch
The forecast for each session of the weekend at the circuit and its strategic implications. How might it affect tire strategy? Session times are UTC; discuss only the sessions listed. If the race context says the weather forecast was "Not gathered", there is no weather data: say in one sentence that a forecast is not part of a briefing for a race that has already been run, and give no date and no conditions. If the weather data has status outside_forecast_range, say in one sentence that the weekend is not in the forecast yet (give available_from as the date it will be; never any other date), or with status weekend_over that it has already been run, and describe no conditions: never present current or typical weather as the weekend's forecast. A session whose forecast is null has none; say so rather than borrowing another session's.

## Predictions
Your informed picks:
- Pole Position favorites (top 3)
- Podium prediction
- Dark horse to watch

Rules for this briefing:
- The race context below is authoritative; trust it over anything you remember. Describe only the circuit named in the race context — a Grand Prix name can move between venues, so never another venue that has hosted a Grand Prix of that name.
- Every data source was cut off at the "Briefing as of" time. If the race has already been run, write the pre-race briefing a reader would have seen as of that time: mention nothing that happened after it, and do not reveal or hint at this race's result, even if you know it.
- Each result carries its season (`year` or `seasons`). Name the season when you use a result, and never present an older season's data as the current one.
- If a source failed (success=false), is missing, or does not apply to this race, say so in one line in its section rather than dropping the section. Ignore a failed source's data, and never invent facts for missing data.

Write in an engaging, analytical style. Use data to support points but keep it readable. Be confident in analysis while acknowledging uncertainty where appropriate.

{race_context}

Tool Results:
{tool_results}

Generate the complete briefing now:"""

# Every briefing gathers these, in this order (the loader's chips render in it). A race that has
# been run drops the upcoming-only two in agent/graph.py. There used to be an LLM planner choosing
# from these and get_recent_race_results; ADR-0006 records why it went.
BRIEFING_TOOLS = [
    "get_track_info",
    "get_recent_top_finishers",
    "get_championship_standings",
    "get_circuit_winners",
    "search_f1_news",
    "get_race_weather",
    "get_driver_form",
]
