/**
 * Integration test for BriefingChat.
 *
 * `use-briefing.test.tsx` pins the hook's ownership of `startedAt`, `step` and the tool
 * trace; `briefing-loader.test.tsx` pins the panel's obedience to those same props. Neither
 * covers the five-line joint in `briefing-chat.tsx` that passes one to the other — a
 * plausible "simplification" there (e.g. `startedAt={Date.now()}` instead of the hook's
 * value) breaks the elapsed timer while every other test stays green. This drives the real
 * `streamBriefing` through `BriefingChat` with only `fetch` faked, the same harness as
 * `use-briefing.test.tsx`, and asserts the wiring end to end.
 */

import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { BriefingChat } from '@/components/briefing/briefing-chat';
import { MODEL_BUSY_ERROR, MODEL_BUSY_TRUNCATED } from '@/lib/constants';
import { focusRing, focusRingOnRedFill } from '@/lib/focus';
import { blendOver, contrastRatio, MIN_CONTRAST } from '@/lib/team-utils';
import { ChunkFeed, fixtureText, frame } from './sse';
import { cutAfter, cutBefore, cutInsideData } from './sse-cuts';
import { placeholderNeutrals, restingTextNeutrals, ZINC } from './zinc';

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** Let a pending promise chain (fetch, JSON parsing, the SSE reader) settle. */
async function settle(ms = 0): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

const RACES = [
  {
    name: 'Monaco Grand Prix',
    location: 'Monaco',
    country: 'Monaco',
    date: '2099-05-25',
    round: 8,
  },
];

/**
 * The one painted copy of the elapsed value.
 *
 * `MegaStat` renders its value **twice** — an `aria-hidden` twin that reserves the numeral's
 * width so a ticking counter cannot reflow the row, plus the painted copy — so a bare
 * `getByText` now finds two nodes and throws. Filtering to the copy outside every `aria-hidden`
 * subtree keeps the assertion identical in meaning, and the `toHaveLength(1)` is itself the
 * guard: if the accessible copy ever became the hidden one, this fails rather than passing on
 * the decoration. `briefing-loader.test.tsx` carries the same helper for the same reason.
 */
function elapsedRun(pattern: RegExp): HTMLElement {
  const painted = screen.getAllByText(pattern).filter((el) => !el.closest('[aria-hidden="true"]'));
  expect(painted).toHaveLength(1);
  return painted[0]!;
}

/**
 * `BriefingChat` also mounts `RaceSelector`, whose calendar now arrives through `useRaces`, which
 * fetches `/api/races/:year` on its own. Route on the URL so both callers share one `fetch` stub,
 * the way the real app does.
 */
function stubFetch(feed: ChunkFeed): void {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.includes('/api/races/')) {
      return { ok: true, json: async () => ({ races: RACES }) } as unknown as Response;
    }
    return feed.fetch();
  }) as typeof fetch;
}

describe('BriefingChat wiring', () => {
  it('feeds the hook state into the loader: startedAt, the active stage and a tool label', async () => {
    const feed = new ChunkFeed();
    stubFetch(feed);

    render(<BriefingChat />);
    await settle(); // RaceSelector's own fetch effect

    fireEvent.change(screen.getByLabelText('Circuit name'), { target: { value: 'Monaco' } });
    fireEvent.click(screen.getByRole('button', { name: /generate/i }));
    await settle(); // starts the stream

    feed.push(frame('status', { step: 'gathering', message: 'Gathering race data...' }));
    await settle(1000);

    // Pushed partway through the run: if `startedAt` were recomputed on this render
    // (rather than owned by the hook) the elapsed baseline would jump forward here.
    feed.push(frame('tool_result', { tool: 'get_track_info', success: true }));
    await settle(2000);

    expect(elapsedRun(/0:03\.0/)).toBeInTheDocument();
    expect(screen.getByText('Gather race data').closest('li')).toHaveAttribute(
      'data-state',
      'active',
    );
    expect(screen.getByText('Track profile')).toBeInTheDocument();
  });

  it('shows a pending chip from the plan before any tool has returned', async () => {
    // Pins `toolPlan={toolPlan}` at the `BriefingLoader` call site — a plausible
    // simplification that dropped the prop would leave the hook's plan on the floor and
    // nothing else in the suite would catch it.
    const feed = new ChunkFeed();
    stubFetch(feed);

    render(<BriefingChat />);
    await settle(); // RaceSelector's own fetch effect

    fireEvent.change(screen.getByLabelText('Circuit name'), { target: { value: 'Monaco' } });
    fireEvent.click(screen.getByRole('button', { name: /generate/i }));
    await settle(); // starts the stream

    feed.push(frame('tool_plan', { tools: ['get_track_info'] }));
    await settle();

    expect(screen.getByText('Track profile').closest('li')).toHaveAttribute(
      'data-state',
      'pending',
    );
  });

  it('locks the race selector once a submit is in flight', async () => {
    // Pins `disabled={loading}` at the `RaceSelector` call site — nothing else in the
    // suite would catch a regression that dropped it back to always-live buttons.
    const feed = new ChunkFeed();
    stubFetch(feed);

    render(<BriefingChat />);
    await settle(); // RaceSelector's own fetch effect

    fireEvent.change(screen.getByLabelText('Circuit name'), { target: { value: 'Monaco' } });
    fireEvent.click(screen.getByRole('button', { name: /generate/i }));
    await settle(); // starts the stream

    expect(screen.getByRole('button', { name: /monaco grand prix/i })).toBeDisabled();
  });
});

/**
 * The empty state and the two props the spec's Phase 6 design turns on.
 *
 * Both `loading={loading}` on `BriefingCard` and `complete={!loading}` on `ToolTrace` are one-word
 * call-site props whose absence is invisible to every other suite: the card would simply reveal
 * its final block while that block is still being written (spec rule 3 — the strobe), and the
 * trace would never draw its laurel. Nothing but a wiring test catches either.
 */
/**
 * The form's two controls, asserted against `lib/focus.ts`'s exports rather than against copies of
 * their class strings — a literal here would let the shared token move while this form silently
 * kept the old shape, which is the drift the shared file exists to close.
 *
 * Both rings are painted on the **form card**, `bg-zinc-900`, not on either control's own fill and
 * not on the page: a Tailwind ring is an outer box-shadow, so it lands outside the control's border
 * box. Red measures 3.57:1 there, over WCAG 2.4.11's 3:1 non-text bar — which is why the input's
 * ring stays red and flush, and why the Generate button's does not: that button is filled with
 * `f1-red`, and red on red is 1.00:1.
 */
describe('BriefingChat focus rings', () => {
  beforeEach(() => {
    // Neither assertion needs the calendar; an unstubbed fetch would still be called by useRaces.
    stubFetch(new ChunkFeed());
  });

  it('gives the circuit input the branch ring, flush', async () => {
    render(<BriefingChat />);
    await settle();

    const input = screen.getByLabelText('Circuit name');

    for (const token of focusRing.split(' ')) {
      expect(input.classList.contains(token), `${token} missing from the input`).toBe(true);
    }
    // The vendored `components/ui/input.tsx` ships `ring-1`; the token restates `ring-2` so that
    // twMerge drops it. If the merge ever stopped winning, this is where it shows.
    expect(input.classList.contains('focus-visible:ring-1')).toBe(false);
    expect(input.className).not.toMatch(/ring-offset/);
  });

  it('gives the red Generate button the inverse ring, offset in the card colour', async () => {
    render(<BriefingChat />);
    await settle();

    const button = screen.getByRole('button', { name: /generate/i });

    for (const token of focusRingOnRedFill.split(' ')) {
      expect(button.classList.contains(token), `${token} missing from Generate`).toBe(true);
    }
    // Without an explicit offset colour Tailwind's default is white, which would paint a white
    // band around a red pill on a near-black card.
    expect(button.classList.contains('focus-visible:ring-offset-zinc-900')).toBe(true);
  });
});

describe('BriefingChat empty state and reveal wiring', () => {
  it('replaces the car emoji with a display heading and keeps the instruction verbatim', async () => {
    stubFetch(new ChunkFeed());
    render(<BriefingChat />);
    await settle();

    expect(screen.getByRole('heading', { name: /select a race/i })).toBeInTheDocument();
    // The original sentence is the only instruction on the screen and survives the restyle.
    expect(
      screen.getByText('Select a race or enter a Grand Prix to generate your briefing'),
    ).toBeInTheDocument();
    // Every emoji on this page went in Phase 6 — the car here, the flag on the card's title, the
    // wrench on the trace, the cross on the error banner. Pinned by the four exact characters
    // rather than by a range: the `u` flag a range needs is rejected under this project's
    // compile target (TS1501), and naming them says which four went and why anyway.
    const body = document.body.textContent ?? '';
    for (const emoji of ['🏎️', '🏁', '🔧', '❌']) {
      expect(body, `${emoji} came back to /briefing`).not.toContain(emoji);
    }
  });

  it('holds the empty-state circuit at the opacity its contrast depends on', async () => {
    stubFetch(new ChunkFeed());
    const { container } = render(<BriefingChat />);
    await settle();

    // Not decoration: `zinc-500` strokes composited at full strength over this page's backdrop
    // drag `ink` to 4.37:1 and `zinc-300` to 3.27:1, both failing. At 0.20 the worst backdrop a
    // glyph here sits on measures 5.03:1 for `zinc-400` and 11.68:1 for `ink`. The class is the
    // only thing jsdom can see, so it is the only thing that can guard the measurement.
    const glow = container.querySelector('.opacity-\\[0\\.20\\]');
    expect(glow, 'the empty-state circuit lost its opacity cap').not.toBeNull();
    expect(glow).toHaveAttribute('aria-hidden', 'true');
    // Decorative and behind a heading — it must never eat the pointer.
    expect(glow?.className).toMatch(/(^|\s)pointer-events-none(\s|$)/);
  });

  it('keeps every empty-state text run above the floor over that circuit', async () => {
    stubFetch(new ChunkFeed());
    const { container } = render(<BriefingChat />);
    await settle();

    // The worst backdrop in the empty state is the plain outline at 0.20 over the page's topo
    // composite — not the bare page — so measuring against `zinc-950` would pass a run that
    // fails on screen. This is the mistake CLAUDE.md records shipping twice.
    const page = blendOver(ZINC['300']!, 0.12, '#09090b');
    const worst = blendOver(ZINC['500']!, 0.2, page);

    const neutrals = restingTextNeutrals(container);
    expect(neutrals.length, 'no runs found — the helper is measuring nothing').toBeGreaterThan(0);
    for (const { hex, text } of neutrals) {
      expect(
        contrastRatio(hex, worst),
        `"${text}" is unreadable over the circuit`,
      ).toBeGreaterThanOrEqual(MIN_CONTRAST);
    }
  });

  it('keeps the primary input’s placeholder readable on the field it sits in', async () => {
    /*
     * The one run on this page that the whole contrast sweep could not see. A placeholder is an
     * attribute rather than a text node and its colour is a `placeholder:` variant rather than a
     * plain class, so `restingTextNeutrals` reports nothing about it — which is how
     * `placeholder:text-zinc-500` survived a phase of contrast work at **3.08:1**.
     *
     * Measured against `zinc-800`, the field's *own* opaque fill, not against the page: the input
     * paints `bg-zinc-800`, and white-over-dark makes each layer lighter, so judging this against
     * the darker page backdrop would report it optimistically — the same wrong-background failure
     * `CLAUDE.md` records shipping twice on `/teams`.
     *
     * It also matters more than the ratio alone suggests: this is the primary input's only
     * affordance, and the sentence in it is where the example circuit names live.
     */
    stubFetch(new ChunkFeed());
    const { container } = render(<BriefingChat />);
    await settle();

    const fieldFill = ZINC['800']!;
    const placeholders = placeholderNeutrals(container);

    expect(placeholders.length, 'no placeholder colours found — the helper sees nothing').toBe(1);
    for (const { hex, text } of placeholders) {
      expect(
        contrastRatio(hex, fieldFill),
        `the placeholder "${text}" is unreadable on the field`,
      ).toBeGreaterThanOrEqual(MIN_CONTRAST);
    }

    // The premise: the shade this moved off genuinely cannot pass here, so the assertion above is
    // measuring a bar something can fail rather than one nothing can.
    expect(contrastRatio(ZINC['500']!, fieldFill)).toBeLessThan(MIN_CONTRAST);
  });

  it('tells the card the stream is still writing, so the final block stays bare', async () => {
    const feed = new ChunkFeed();
    stubFetch(feed);
    render(<BriefingChat />);
    await settle();

    fireEvent.change(screen.getByLabelText('Circuit name'), { target: { value: 'Monaco' } });
    fireEvent.click(screen.getByRole('button', { name: /generate/i }));
    await settle();

    feed.push(frame('briefing_delta', { content: '## One\n\nFirst.\n\n## Two\n\nStill writing' }));
    await settle(200); // past the hook's 80ms flush

    const blocks = document.querySelectorAll('[data-reveal-ordinal]');
    expect(blocks.length, 'no reveal-wrapped blocks rendered').toBeGreaterThan(1);

    /**
     * Rule 3 removes the **bar**, not the block's identity: every block keeps its
     * `data-reveal-ordinal` so its ordinal stays stable across the ~12 re-parses a second the
     * flush interval produces, and only the `aria-hidden` redaction span is withheld. Asserting
     * the wrapper were absent would pin the opposite of the design — the ordinal surviving is
     * precisely what stops the earlier bars restarting.
     */
    const barsIn = (text: string): number => {
      const wrapper = screen.getByText(text).closest('[data-reveal-ordinal]');
      expect(wrapper, `"${text}" is not inside a reveal block`).not.toBeNull();
      return wrapper!.querySelectorAll('[aria-hidden="true"]').length;
    };

    // The block the synthesizer is still appending to carries no bar. A bar there re-wipes on
    // every 80ms flush and the page strobes.
    expect(barsIn('Still writing'), 'the growing final block was given a bar').toBe(0);
    expect(barsIn('First.'), 'a settled block lost its bar').toBeGreaterThan(0);
  });

  it('tells the trace the run has finished once the terminal event lands', async () => {
    const feed = new ChunkFeed();
    stubFetch(feed);
    render(<BriefingChat />);
    await settle();

    fireEvent.change(screen.getByLabelText('Circuit name'), { target: { value: 'Monaco' } });
    fireEvent.click(screen.getByRole('button', { name: /generate/i }));
    await settle();

    feed.push(frame('tool_result', { tool: 'get_track_info', success: true }));
    feed.push(frame('briefing', { content: '## Done\n\nComplete.', truncated: false }));
    feed.close();
    await settle(200);

    // `complete={!loading}` — the laurel is the visible consequence, and it only exists once the
    // stream has ended. The trace is mounted from the first flush, so "rendered" is not "done".
    const trace = screen.getByRole('button', { name: /agent tool trace/i });
    expect(trace.querySelector('svg'), 'the completed trace drew no laurel').not.toBeNull();
  });
});

/**
 * The cost guard's refusals, end to end through the page. Busy and limit states are not
 * failures, so they get the neutral `role="status"` box and never the red `role="alert"` one;
 * while the wait is pending every control that could start a briefing is locked and says so.
 */
function stubRefusal(status: number, body: Record<string, unknown>): void {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.includes('/api/races/')) {
      return { ok: true, json: async () => ({ races: RACES }) } as unknown as Response;
    }
    return {
      ok: false,
      status,
      json: async () => body,
      headers: { get: () => null },
    } as unknown as Response;
  }) as typeof fetch;
}

async function generate(): Promise<void> {
  fireEvent.change(screen.getByLabelText('Circuit name'), { target: { value: 'Monaco' } });
  fireEvent.click(screen.getByRole('button', { name: /^generate$/i }));
  await settle();
}

describe('BriefingChat busy and limit states', () => {
  it('shows a busy refusal in a status box, not the error box', async () => {
    stubRefusal(503, { code: 'busy', retry_after_seconds: 10, limit: 2 });
    render(<BriefingChat />);
    await settle();

    await generate();

    expect(screen.getByRole('status')).toHaveTextContent(
      'Another briefing is being generated. Try again in 10s.',
    );
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('locks Generate and the race chips and shows the countdown on the button', async () => {
    stubRefusal(503, { code: 'busy', retry_after_seconds: 10, limit: 2 });
    render(<BriefingChat />);
    await settle();

    await generate();

    const button = screen.getByRole('button', { name: /retry in 10s/i });
    expect(button).toBeDisabled();
    expect(screen.getByRole('button', { name: /monaco grand prix/i })).toBeDisabled();
  });

  it('ticks the countdown down and re-enables everything when it reaches zero', async () => {
    stubRefusal(503, { code: 'busy', retry_after_seconds: 3, limit: 2 });
    render(<BriefingChat />);
    await settle();
    await generate();

    await settle(1000);
    expect(screen.getByRole('button', { name: /retry in 2s/i })).toBeDisabled();
    expect(screen.getByRole('status')).toHaveTextContent('Try again in 2s.');

    await settle(2000);
    expect(screen.getByRole('button', { name: /^generate$/i })).toBeEnabled();
    expect(screen.getByRole('button', { name: /monaco grand prix/i })).toBeEnabled();
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('announces a busy wait once rather than every second', async () => {
    // A live region re-announces on every change; the ticking number is painted outside the
    // accessible text, which carries the wait as it stood when the refusal arrived.
    stubRefusal(503, { code: 'busy', retry_after_seconds: 10, limit: 2 });
    render(<BriefingChat />);
    await settle();
    await generate();
    const before = screen.getByRole('status').querySelector('.sr-only')?.textContent;

    await settle(3000);

    expect(screen.getByRole('status').querySelector('.sr-only')?.textContent).toBe(before);
    expect(before).toContain('10 seconds');
  });

  it('names the hourly limit the server sent', async () => {
    stubRefusal(429, { code: 'rate_limited', retry_after_seconds: 1200, limit: 3 });
    render(<BriefingChat />);
    await settle();

    await generate();

    expect(screen.getByRole('status')).toHaveTextContent(
      /You've used your 3 briefings for this hour\. Next one (tomorrow )?at .+\./,
    );
    expect(screen.getByRole('button', { name: /retry in 20:00/i })).toBeDisabled();
  });

  it('says when the daily budget resets', async () => {
    stubRefusal(503, { code: 'daily_cap', retry_after_seconds: 7200, limit: 100 });
    render(<BriefingChat />);
    await settle();

    await generate();

    expect(screen.getByRole('status')).toHaveTextContent(
      /Today's briefing budget is used up\. It resets (tomorrow )?at .+\./,
    );
    expect(screen.getByRole('button', { name: /retry in 2:00:00/i })).toBeDisabled();
  });

  it('shows a daily cap that arrives mid-stream as the same notice, not an error', async () => {
    // Gemini's own day ran out inside an admitted run: the real captured stream ends on an error
    // event carrying the refusal's body, and the reader is told when to come back.
    const feed = new ChunkFeed();
    stubFetch(feed);
    render(<BriefingChat />);
    await settle();
    await generate();

    feed.push(fixtureText('quota-exhausted.sse'));
    feed.close();
    await settle();

    expect(screen.getByRole('status')).toHaveTextContent(
      /^Today's briefing budget is used up\. It resets (tomorrow )?at .+\.$/,
    );
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: /retry in 21:00:00/i })).toBeDisabled();
  });

  it('tells the reader a briefing Gemini’s overload cut short is on Google’s side', async () => {
    // The real captured stream: a restart, then a second 503 that left the briefing truncated.
    const feed = new ChunkFeed();
    stubFetch(feed);
    render(<BriefingChat />);
    await settle();
    await generate();

    feed.push(fixtureText('truncated-model-busy.sse'));
    feed.close();
    await settle();

    expect(screen.getByText(MODEL_BUSY_TRUNCATED)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows Gemini’s overload before any prose in the error box, naming Google', async () => {
    const feed = new ChunkFeed();
    stubFetch(feed);
    render(<BriefingChat />);
    await settle();
    await generate();

    feed.push(fixtureText('model-busy.sse'));
    feed.close();
    await settle();

    expect(screen.getByRole('alert')).toHaveTextContent(MODEL_BUSY_ERROR);
  });

  it('hides the empty state while a notice is up', async () => {
    stubRefusal(503, { code: 'busy', retry_after_seconds: 10, limit: 2 });
    render(<BriefingChat />);
    await settle();

    await generate();

    expect(screen.queryByText('Select a race')).toBeNull();
  });

  it('shows a deadline as an error, in the error box', async () => {
    const feed = new ChunkFeed();
    stubFetch(feed);
    render(<BriefingChat />);
    await settle();
    await generate();

    feed.push(frame('error', { message: 'Stopped.', code: 'deadline' }));
    feed.close();
    await settle();

    expect(screen.getByRole('alert')).toHaveTextContent(
      'This briefing took too long and was stopped. Try again.',
    );
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('sets the notice text in a fixed size, never a breakpoint-scoped text-base', async () => {
    // `sm:text-base` resolves to this theme's colour token and paints the text #09090b.
    stubRefusal(503, { code: 'busy', retry_after_seconds: 10, limit: 2 });
    render(<BriefingChat />);
    await settle();
    await generate();

    const box = screen.getByRole('status');
    for (const el of [box, ...Array.from(box.querySelectorAll('*'))]) {
      expect(el.className).not.toMatch(/(^|\s)\w+:text-base(\s|$)/);
    }
  });
});

/**
 * A stream that ends before its terminal event, through the page. Every broken stream is the
 * real `clean.sse` cut at runtime (`sse-cuts.ts`).
 */
const WITH_PROSE =
  'The connection dropped before this briefing finished — what you see is incomplete.';
const BEFORE_PROSE = 'The connection dropped before the briefing started. Try again.';

/** Serve each briefing request the next of `responses`; `/api/races/` as everywhere else. */
function stubBriefings(...responses: { fetch: () => Promise<Response> }[]): string[] {
  const queries: string[] = [];
  let call = 0;
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.includes('/api/races/')) {
      return { ok: true, json: async () => ({ races: RACES }) } as unknown as Response;
    }
    queries.push((JSON.parse(String(init?.body)) as { query: string }).query);
    return responses[call++]!.fetch();
  }) as typeof fetch;
  return queries;
}

function served(text: string): ChunkFeed {
  const feed = new ChunkFeed();
  feed.push(text);
  feed.close();
  return feed;
}

function traceHasLaurel(): boolean {
  return screen.getByRole('button', { name: /agent tool trace/i }).querySelector('svg') !== null;
}

describe('BriefingChat interrupted stream', () => {
  const clean = fixtureText('clean.sse');

  async function interruptedBy(...responses: { fetch: () => Promise<Response> }[]) {
    const queries = stubBriefings(...responses);
    render(<BriefingChat />);
    await settle();
    await generate();
    await settle(200);
    return queries;
  }

  it('keeps the prose that arrived and says it is incomplete', async () => {
    await interruptedBy(served(cutAfter(clean, 'briefing_delta', 3)));

    expect(screen.getByRole('heading', { name: 'Monaco' })).toBeInTheDocument();
    expect(screen.getByText('Tight.')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(WITH_PROSE);
    expect(screen.getByRole('button', { name: 'Try again' })).toBeEnabled();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('never tells the trace an interrupted run finished', async () => {
    await interruptedBy(served(cutAfter(clean, 'briefing_delta', 3)));

    expect(traceHasLaurel(), 'an interrupted run drew the finished laurel').toBe(false);
  });

  it('keeps its wording apart from the truncation note', async () => {
    await interruptedBy(served(cutAfter(clean, 'briefing_delta', 3)));

    expect(screen.queryByText(/stopped early/)).toBeNull();
  });

  it('says the briefing never started when the stream was cut before any prose', async () => {
    await interruptedBy(served(cutBefore(clean, 'briefing_delta')));

    expect(screen.getByRole('status')).toHaveTextContent(BEFORE_PROSE);
    expect(screen.getByRole('button', { name: 'Try again' })).toBeEnabled();
    // Neither the loader nor the empty state: the page says what happened instead.
    expect(screen.queryByText('Generating briefing')).toBeNull();
    expect(screen.queryByText('Select a race')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows only the whole frames of a stream cut mid-data line', async () => {
    await interruptedBy(served(cutInsideData(clean, 'briefing_delta', 2)));

    expect(screen.getByRole('heading', { name: 'Mon' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(WITH_PROSE);
  });

  it('treats a stream cut after briefing but before complete as finished', async () => {
    await interruptedBy(served(cutAfter(clean, 'briefing')));

    expect(screen.getByText('Tight.')).toBeInTheDocument();
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(traceHasLaurel()).toBe(true);
  });

  it('shows the note, not the generic error, when the connection drops mid-read', async () => {
    const feed = new ChunkFeed();
    feed.push(cutAfter(clean, 'briefing_delta', 3));
    feed.fail(new TypeError('network error'));

    await interruptedBy(feed);

    expect(screen.getByRole('status')).toHaveTextContent(WITH_PROSE);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('asks for the same race again from Try again, and finishes normally', async () => {
    const queries = await interruptedBy(
      served(cutAfter(clean, 'briefing_delta', 1)),
      served(clean),
    );
    fireEvent.change(screen.getByLabelText('Circuit name'), { target: { value: 'Spa' } });

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await settle(200);

    expect(queries).toEqual(['Monaco', 'Monaco']);
    expect(screen.getByText('Tight.')).toBeInTheDocument();
    expect(screen.queryByRole('status')).toBeNull();
    expect(traceHasLaurel()).toBe(true);
  });

  it('keeps the prose and counts down on Try again when the retry is refused', async () => {
    const refusal = {
      fetch: () =>
        Promise.resolve({
          ok: false,
          status: 503,
          json: async () => ({ code: 'busy', retry_after_seconds: 10, limit: 2 }),
          headers: { get: () => null },
        } as unknown as Response),
    };
    await interruptedBy(served(cutAfter(clean, 'briefing_delta', 3)), refusal);

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await settle();

    expect(screen.getByText('Tight.')).toBeInTheDocument();
    const statuses = screen.getAllByRole('status').map((el) => el.textContent);
    expect(statuses).toContain(WITH_PROSE);
    expect(statuses.some((text) => text?.includes('Another briefing is being generated'))).toBe(
      true,
    );
    const retries = screen.getAllByRole('button', { name: /retry in 10s/i });
    expect(retries).toHaveLength(2); // Generate and Try again, both waiting it out
    for (const button of retries) expect(button).toBeDisabled();

    await settle(10_000);
    expect(screen.getByRole('button', { name: 'Try again' })).toBeEnabled();
  });

  it('sets the note in a fixed size, never a breakpoint-scoped text-base', async () => {
    await interruptedBy(served(cutAfter(clean, 'briefing_delta', 3)));

    const box = screen.getByRole('status').parentElement!;
    for (const el of [box, ...Array.from(box.querySelectorAll('*'))]) {
      expect(el.className).not.toMatch(/(^|\s)\w+:text-base(\s|$)/);
    }
  });
});
