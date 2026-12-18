/**
 * API types — the discriminated union matching SSE events emitted by
 * backend/api/routes.py event_generator(), and the envelopes its REST routes return.
 */
import type { ConstructorStanding, DriverStanding, RaceInfo, StandingsRound } from './f1';

export type StreamEvent =
  | { type: 'status'; data: { step: string; message: string } }
  | { type: 'tool_plan'; data: { tools: string[] } }
  | { type: 'race_info'; data: RaceInfo }
  | { type: 'tool_result'; data: { tool: string; success: boolean; cached?: boolean } }
  | { type: 'briefing_delta'; data: { content: string } }
  /**
   * Gemini answered 503 "high demand" part way through the prose and the server is writing the
   * briefing again: every delta before this one is to be dropped (ADR-0002, as amended).
   */
  | { type: 'briefing_reset'; data: { reason: TruncationReason } }
  /**
   * `reason` is present only on a truncated briefing whose cause the reader can be told:
   * `model_busy`, Gemini's 503 "high demand".
   */
  | { type: 'briefing'; data: { content: string; truncated: boolean; reason?: TruncationReason } }
  | { type: 'complete'; data: { message: string } }
  /**
   * `code` is present only when the run stopped before any prose existed. `deadline`: the
   * server's deadline — a deadline after prose is not an error at all, it arrives as a `briefing`
   * with `truncated: true` (ADR-0002). `daily_cap`: Gemini's own daily quota ran out inside the
   * run, and the event carries the cost guard's refusal body — `retry_after_seconds` and `limit` —
   * so the page shows the same notice as a refusal at admission. `model_busy`: Gemini answered
   * 503 "high demand" and the server could not ask again.
   */
  | {
      type: 'error';
      data: {
        message: string;
        code?: 'deadline' | 'daily_cap' | 'model_busy';
        retry_after_seconds?: number;
        limit?: number;
      };
    }
  /**
   * Not sent by the server: `streamBriefing` yields it when the stream ends before either
   * terminal event — `briefing` or `error` — arrived. `ended` is a body that closed early,
   * `failed` a read that rejected (the connection dropped). Distinct from a `briefing` with
   * `truncated: true`, which is the server *knowing* the prose stopped short (ADR-0002).
   */
  | { type: 'interrupted'; data: { reason: 'ended' | 'failed' } };

/** Why the server restarted or cut short a briefing, when the reader can be told. */
export type TruncationReason = 'model_busy';

/**
 * Why the briefing routes refused to start a run, from the JSON body of their 429 / 503 — refused
 * before the event stream opens. `daily_cap` alone can also arrive as an `error` event, when
 * Gemini's daily quota ran out inside a run the guard had admitted.
 */
export type BriefingRejectionCode = 'busy' | 'rate_limited' | 'daily_cap';

/**
 * `GET /api/standings/{year}`. Rows arrive already ranked — ties broken on the Grand Prix
 * countback, then car number (team name for constructors) — so they render in served order and
 * are never re-sorted.
 *
 * A season with no results yet is a 200 with `races_completed: 0` and both tables empty, not an
 * error: it is an answer rather than an outage, so the page states it instead of offering a
 * retry. It covers a season that has not started and first results not yet published, which a
 * later load does change. Empty tables are the tell, not the count: a season whose only held
 * session is a sprint has real rows at `races_completed: 0`.
 */
export interface StandingsResponse {
  year: number;
  races_completed: number;
  /** The axis of each row's `points_by_round`; empty when the tables are. */
  rounds: StandingsRound[];
  drivers: DriverStanding[];
  constructors: ConstructorStanding[];
}
