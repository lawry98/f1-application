"""User-facing error text for API responses.

Internal diagnostics never reach the client. Anything an upstream library or an
unexpected exception produced is logged and replaced with one of the constants
below, because a provider's error payload is neither actionable nor safe to show.

Messages that *are* actionable — "No race found matching 'zandvort'" — are not
here: they are produced by the code that knows the user's input was the problem.
Putting them here would mean routing them through a boundary that cannot tell
the difference, and the whole point of this module is that the boundary does not
have to.

Several constants rather than one because the copy has to match what failed:
"Something went wrong generating this briefing" is wrong for a season calendar
fetch, where no briefing is being generated at all.

This module belongs to the API layer on purpose. Only route handlers replace a
caught exception with fixed text; ``agent/`` and ``tools/`` must not import from
``api/``, and nothing here is needed below that boundary.
"""

GENERIC_BRIEFING_ERROR: str = "Something went wrong generating this briefing. Please try again."

GENERIC_SCHEDULE_ERROR: str = "Could not load the race calendar. Please try again."

GENERIC_STANDINGS_ERROR: str = "Could not load the championship standings. Please try again."

GENERIC_CIRCUIT_WINNERS_ERROR: str = (
    "Could not load this circuit's recent winners. Please try again."
)

# Sent with `code: "deadline"` on the stream's error event, which is what the page keys its own
# copy on; this text is for any client that reads only the message.
BRIEFING_DEADLINE_ERROR: str = "This briefing took too long and was stopped. Please try again."

# Sent with `code: "daily_cap"` on the stream's error event when Gemini's own daily quota ran out
# before the guard's cap did. The page keys on the code and renders the guard's daily-cap notice;
# this text is for any client that reads only the message.
BRIEFING_DAILY_CAP_ERROR: str = (
    "Today's briefing budget is used up. Please try again once it resets."
)

# Sent with `code: "model_busy"` on the stream's error event when Gemini answered 503 "high
# demand" before any prose and the synthesizer could not ask again. Said to be Google's because it
# is: the model is overloaded, and the same request goes through once it is not.
MODEL_BUSY_ERROR: str = (
    "Google's Gemini model is overloaded right now, so this briefing could not be written. "
    "That is on Google's side, not ours. Please try again in a minute."
)
