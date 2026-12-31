/**
 * Clock: card times in wall time become seconds in the finished file.
 *
 * The promises these tests hold the module to: with the evidence the engine can
 * collect, every mark lands within one frame at 30 fps (1/30 s) of where the
 * file really has it, for a file that starts 0 to 800 ms after `start()` and
 * whose clock is up to 200 ppm out over twenty minutes; a single offset that is
 * right at the start is wrong at the end, and this is not; marks stay inside
 * the file, in order, never overlapping; weaker evidence gives a larger claimed
 * error that is never smaller than the real one, and is refused when it is
 * larger than asked for; evidence that disagrees with the measured length is
 * refused, not averaged.
 *
 * The recordings are simulated with known clocks (`clockSim.ts`), plus one real
 * WebM made by ffmpeg (`clock/make_session.py`) whose white frames, found in the
 * file by a separate reader, are where the cards changed. This test reads the
 * file and its saved findings with `node:fs`, `node:path` and `node:crypto`,
 * from the checkout named by `ASTRID_CHECKOUT` as every run of the pack's tests
 * has; nothing is installed.
 */
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  DEFAULT_MAX_ERROR_S,
  mapWavMarks,
  mapWebmMarks,
  wavLengthSeconds,
  type ClockResult,
  type MediaMark,
  type WallMark,
} from '../../../astrid/packs/recorder/ui/recorder/clock';
import { random, simulateCamera, simulateVoice, visits, type Scenario, type Simulation } from './clockSim';

const FRAME = 1 / 30;
const TWENTY_MINUTES = 1200;

function accepted(result: ClockResult) {
  if (!result.ok) throw new Error(`refused: ${result.reason}: ${result.detail}`);
  return result;
}

/** The furthest any mark is from where `truth` puts it (clamped into the file, as marks are). */
function worstError(marks: readonly MediaMark[], wall: readonly WallMark[], truth: (wallMs: number) => number, lengthS: number) {
  const clamp = (s: number) => Math.min(lengthS, Math.max(0, s));
  return Math.max(...marks.flatMap((m, i) => [Math.abs(m.start - clamp(truth(wall[i].startMs))), Math.abs(m.end - clamp(truth(wall[i].endMs)))]));
}

function expectOrderedInsideFile(marks: readonly MediaMark[], lengthS: number) {
  marks.forEach((m, i) => {
    expect(m.start).toBeGreaterThanOrEqual(0);
    expect(m.end).toBeLessThanOrEqual(lengthS);
    expect(m.end).toBeGreaterThanOrEqual(m.start);
    if (i > 0) expect(m.start).toBeGreaterThanOrEqual(marks[i - 1].end);
  });
}

function camera(overrides: Partial<Scenario> = {}): Simulation {
  return simulateCamera({ startedMs: 50_000, startOffsetMs: 400, driftPpm: 200, lengthS: TWENTY_MINUTES, seed: 1, ...overrides });
}

describe('a camera take with the first frame and the pieces timecodes', () => {
  const offsets = [0, 150, 400, 650, 800];
  const drifts = [-200, -80, 0, 120, 200];

  it.each(offsets.flatMap((offset) => drifts.map((drift) => [offset, drift] as const)))(
    'puts every mark within a frame: file starts %i ms late, clock %i ppm',
    (startOffsetMs, driftPpm) => {
      const sim = camera({ startOffsetMs, driftPpm, seed: startOffsetMs + driftPpm + 1000 });
      const marks = visits(sim, 40, startOffsetMs + 7);
      const result = accepted(mapWebmMarks(sim.obs, marks));
      expect(result.fit.startBasis).toBe('first-sample');
      expect(result.fit.rateBasis).toBe('chunk-timecodes');
      expect(result.fit.driftPpm).toBeCloseTo(driftPpm, -1);
      expect(Math.abs(result.fit.fileStartMs - sim.fileStartMs)).toBeLessThan(10);
      const worst = worstError(result.marks, marks, sim.mediaAt, TWENTY_MINUTES);
      expect(worst).toBeLessThanOrEqual(FRAME);
      expect(worst).toBeLessThanOrEqual(result.errorS);
      expectOrderedInsideFile(result.marks, TWENTY_MINUTES);
    },
  );

  it('moves a card shown before the file began to its start, and says so', () => {
    const sim = camera({ startOffsetMs: 800 });
    const marks = visits(sim, 5, 3);
    const result = accepted(mapWebmMarks(sim.obs, marks));
    expect(result.marks[0]).toMatchObject({ start: 0, clipped: true });
    expect(result.marks[1].clipped).toBe(false);
  });

  it('ends a card shown after the last sample at the end of the file', () => {
    const sim = camera({ lengthS: 60 });
    const late = { id: 'late', startMs: sim.obs.endMs + 500, endMs: sim.obs.endMs + 900 };
    const { marks } = accepted(mapWebmMarks(sim.obs, [late]));
    expect(marks[0]).toEqual({ id: 'late', start: 60, end: 60, clipped: true });
  });

  it('keeps its error when a tenth of the pieces arrive after a stall', () => {
    const sim = camera({ stallRate: 0.1, seed: 9 });
    const marks = visits(sim, 40, 5);
    const result = accepted(mapWebmMarks(sim.obs, marks));
    expect(worstError(result.marks, marks, sim.mediaAt, TWENTY_MINUTES)).toBeLessThanOrEqual(FRAME);
  });

  it('is right at the start and at the end where one offset is right only at the start', () => {
    const sim = camera({ startOffsetMs: 300, driftPpm: 200 });
    const first = sim.obs.firstSampleMs as number;
    const naive = (wallMs: number) => (wallMs - first) / 1000;
    const early = sim.wallAt(10);
    const late = sim.wallAt(TWENTY_MINUTES - 10);
    expect(Math.abs(naive(early) - sim.mediaAt(early))).toBeLessThan(FRAME);
    expect(Math.abs(naive(late) - sim.mediaAt(late))).toBeGreaterThan(0.2);

    const marks = [
      { id: 'early', startMs: early, endMs: early + 1000 },
      { id: 'late', startMs: late - 1000, endMs: late },
    ];
    const { marks: mapped } = accepted(mapWebmMarks(sim.obs, marks));
    expect(Math.abs(mapped[0].start - 10)).toBeLessThanOrEqual(FRAME);
    expect(Math.abs(mapped[1].end - (TWENTY_MINUTES - 10))).toBeLessThanOrEqual(FRAME);
  });
});

describe('weaker evidence gives a larger claimed error, never a smaller one than the truth', () => {
  it('uses the final length for the rate when the browser gives no timecodes', () => {
    const sim = camera({ startOffsetMs: 500, seed: 4 });
    const obs = { ...sim.obs, chunks: sim.obs.chunks.map(({ arrivedMs }) => ({ arrivedMs })) };
    const marks = visits(sim, 40, 8);
    const result = accepted(mapWebmMarks(obs, marks));
    expect(result.fit.rateBasis).toBe('final-length');
    expect(result.errorS).toBeGreaterThan(FRAME);
    expect(worstError(result.marks, marks, sim.mediaAt, TWENTY_MINUTES)).toBeLessThanOrEqual(result.errorS);
  });

  it('ignores timecodes that run backwards instead of trusting some of them', () => {
    const sim = camera({ seed: 5 });
    const chunks = sim.obs.chunks.map((c, i) => (i === 300 ? { ...c, timecodeMs: 0 } : c));
    const marks = visits(sim, 10, 2);
    const result = accepted(mapWebmMarks({ ...sim.obs, chunks }, marks));
    expect(result.fit.rateBasis).toBe('final-length');
    expect(worstError(result.marks, marks, sim.mediaAt, TWENTY_MINUTES)).toBeLessThanOrEqual(result.errorS);
  });

  it('bounds the start by the pieces when no first frame was seen, and is exact about how loose that is', () => {
    const quick = camera({ startOffsetMs: 0, seed: 6 });
    const noFirst = (sim: Simulation) => ({ ...sim.obs, firstSampleMs: undefined });
    const marks = visits(quick, 40, 3);
    const tight = accepted(mapWebmMarks(noFirst(quick), marks));
    expect(tight.fit.startBasis).toBe('chunk-bounds');
    expect(worstError(tight.marks, marks, quick.mediaAt, TWENTY_MINUTES)).toBeLessThanOrEqual(tight.errorS);
    expect(tight.errorS).toBeLessThan(FRAME * 2);

    const slow = camera({ startOffsetMs: 800, seed: 6 });
    const slowMarks = visits(slow, 40, 3);
    const refused = mapWebmMarks(noFirst(slow), slowMarks);
    expect(refused).toMatchObject({ ok: false, reason: 'not-precise-enough' });
    expect(refused.ok ? 0 : refused.errorS).toBeGreaterThan(0.3);

    const allowed = accepted(mapWebmMarks(noFirst(slow), slowMarks, 0.6));
    expect(worstError(allowed.marks, slowMarks, slow.mediaAt, TWENTY_MINUTES)).toBeLessThanOrEqual(allowed.errorS);
  });

  it('accepts a short take on the recording window alone, and refuses a long one', () => {
    const bare = (sim: Simulation) => ({ ...sim.obs, firstSampleMs: undefined, chunks: [] });
    const short = camera({ lengthS: 20, startOffsetMs: 120, driftPpm: 100, seed: 7 });
    const marks = visits(short, 6, 1);
    const result = accepted(mapWebmMarks(bare(short), marks, 0.3));
    expect(result.fit).toMatchObject({ startBasis: 'recording-window', rateBasis: 'recording-window' });
    expect(worstError(result.marks, marks, short.mediaAt, 20)).toBeLessThanOrEqual(result.errorS);

    const long = camera({ startOffsetMs: 400, seed: 7 });
    expect(mapWebmMarks(bare(long), visits(long, 6, 1))).toMatchObject({ ok: false, reason: 'not-precise-enough' });
  });

  it('claims an error that holds when the first frame was the neighbour of the one seen', () => {
    const sim = camera({ seed: 11 });
    const off = { ...sim.obs, firstSampleMs: (sim.obs.firstSampleMs as number) + 1000 / 30 };
    const marks = visits(sim, 40, 6);
    const result = accepted(mapWebmMarks(off, marks, 0.2));
    expect(worstError(result.marks, marks, sim.mediaAt, TWENTY_MINUTES)).toBeLessThanOrEqual(result.errorS);
  });
});

describe('evidence that does not fit is refused', () => {
  const sim = camera({ seed: 12 });
  const marks = visits(sim, 5, 4);

  it('a file shorter than the pieces say, as a cut-off one would be', () => {
    expect(mapWebmMarks({ ...sim.obs, lengthS: TWENTY_MINUTES - 2 }, marks)).toMatchObject({ ok: false, reason: 'clocks-disagree' });
  });

  it('a file whose seconds do not match the time recorded, with no pieces to say otherwise', () => {
    const obs = { ...sim.obs, chunks: [], lengthS: TWENTY_MINUTES - 5 };
    expect(mapWebmMarks(obs, marks)).toMatchObject({ ok: false, reason: 'clocks-disagree' });
  });

  it('a file longer than the recording took', () => {
    const obs = { ...sim.obs, firstSampleMs: undefined, chunks: [], lengthS: TWENTY_MINUTES + 5 };
    expect(mapWebmMarks(obs, marks)).toMatchObject({ ok: false, reason: 'clocks-disagree' });
  });

  it('a first frame outside the recording', () => {
    expect(mapWebmMarks({ ...sim.obs, firstSampleMs: sim.obs.startedMs - 500 }, marks)).toMatchObject({ ok: false, reason: 'clocks-disagree' });
  });

  it('no measured length', () => {
    expect(mapWebmMarks({ ...sim.obs, lengthS: Number.NaN }, marks)).toMatchObject({ ok: false, reason: 'no-length' });
    expect(mapWebmMarks({ ...sim.obs, lengthS: 0 }, marks)).toMatchObject({ ok: false, reason: 'no-length' });
  });

  it('marks that overlap, run backwards or have no time', () => {
    const [a, b] = marks;
    expect(mapWebmMarks(sim.obs, [a, { ...b, startMs: a.endMs - 1 }])).toMatchObject({ ok: false, reason: 'bad-marks' });
    expect(mapWebmMarks(sim.obs, [{ ...a, endMs: a.startMs - 1 }])).toMatchObject({ ok: false, reason: 'bad-marks' });
    expect(mapWebmMarks(sim.obs, [{ ...a, startMs: Number.NaN }])).toMatchObject({ ok: false, reason: 'bad-marks' });
  });

  it('a stop before the start', () => {
    expect(mapWebmMarks({ ...sim.obs, endMs: sim.obs.startedMs - 1 }, marks)).toMatchObject({ ok: false, reason: 'bad-observations' });
  });
});

describe('a voice take counted in samples', () => {
  const lengthS = TWENTY_MINUTES;

  it.each([-200, 0, 200])('puts every mark within a frame with the latency known: %i ppm', (driftPpm) => {
    const sim = simulateVoice({ driftPpm, lengthS, latencyS: 0.02, seed: 21, firstCapturedMs: 77_000 });
    const marks: WallMark[] = Array.from({ length: 30 }, (_, i) => ({
      id: `v${i}`,
      startMs: sim.wallAt(1 + i * 39.7),
      endMs: sim.wallAt(1 + (i + 1) * 39.7),
    }));
    const result = accepted(mapWavMarks(sim.obs, marks));
    expect(result.fit).toMatchObject({ startBasis: 'sample-counts', rateBasis: 'sample-counts' });
    expect(result.fit.driftPpm).toBeCloseTo(driftPpm, -1);
    const worst = worstError(result.marks, marks, sim.mediaAt, lengthS);
    expect(worst).toBeLessThanOrEqual(FRAME);
    expect(worst).toBeLessThanOrEqual(result.errorS);
    expectOrderedInsideFile(result.marks, lengthS);
  });

  it('claims the delay it could not read, and is not further out than that', () => {
    const sim = simulateVoice({ driftPpm: 150, lengthS, latencyS: 0.025, seed: 22, firstCapturedMs: 5_000 });
    const marks = [{ id: 'a', startMs: sim.wallAt(600), endMs: sim.wallAt(900) }];
    const known = accepted(mapWavMarks(sim.obs, marks));
    const unknown = accepted(mapWavMarks({ ...sim.obs, latencyS: null }, marks));
    expect(unknown.errorS).toBeGreaterThan(known.errorS + 0.02);
    expect(worstError(unknown.marks, marks, sim.mediaAt, lengthS)).toBeLessThanOrEqual(unknown.errorS);
  });

  it('measures its length in samples', () => {
    expect(wavLengthSeconds(96_000, 48_000)).toBe(2);
    const sim = simulateVoice({ driftPpm: 0, lengthS: 30, latencyS: 0, seed: 23, firstCapturedMs: 0 });
    const { marks } = accepted(mapWavMarks(sim.obs, [{ id: 'a', startMs: -5000, endMs: 1e9 }]));
    expect(marks[0]).toEqual({ id: 'a', start: 0, end: 30, clipped: true });
  });

  it('refuses readings that are not in order, a counter that does not match the wall clock, and no samples', () => {
    const sim = simulateVoice({ driftPpm: 0, lengthS: 30, latencyS: 0, seed: 24, firstCapturedMs: 0 });
    const marks = [{ id: 'a', startMs: 1000, endMs: 2000 }];
    expect(mapWavMarks({ ...sim.obs, readings: [...sim.obs.readings].reverse() }, marks)).toMatchObject({ reason: 'bad-observations' });
    expect(mapWavMarks({ ...sim.obs, readings: sim.obs.readings.slice(0, 1) }, marks)).toMatchObject({ reason: 'bad-observations' });
    const slow = sim.obs.readings.map((r) => ({ atMs: r.atMs * 1.01, samples: r.samples }));
    expect(mapWavMarks({ ...sim.obs, readings: slow }, marks)).toMatchObject({ reason: 'clocks-disagree' });
    expect(mapWavMarks({ ...sim.obs, totalSamples: 0 }, marks)).toMatchObject({ reason: 'no-length' });
  });
});

/** Windows either side of the ones a rate can and cannot be measured over. */
const WINDOWS = [1.5, 5, 9.9, 10.1, 60];
/** The first frame is only known to a frame: the one seen can be the neighbour of the one the file starts with. */
const START_ERRORS = [-FRAME, 0, FRAME];

/** The recording as seen with the first frame exactly `startError` seconds from the one the file starts with. */
function firstFrameOut(sim: Simulation, startError: number) {
  return { ...sim.obs, firstSampleMs: sim.fileStartMs + startError * 1000 };
}

describe('a short take, where a rate cannot be measured', () => {
  const marksFor = (sim: Simulation) => visits(sim, 2, 17);

  it.each(WINDOWS.flatMap((windowS) => START_ERRORS.map((startError) => [windowS, startError] as const)))(
    'puts both cards within two frames in a %f s take with the first frame %f s out',
    (lengthS, startError) => {
      const sim = simulateCamera({ startedMs: 50_000, startOffsetMs: 300, driftPpm: 150, lengthS, seed: Math.round(lengthS * 100), fps: 30 });
      const marks = marksFor(sim);
      const result = accepted(mapWebmMarks(firstFrameOut(sim, startError), marks));
      const worst = worstError(result.marks, marks, sim.mediaAt, lengthS);
      expect(worst).toBeLessThanOrEqual(2 * FRAME);
      // What it claims is never less than what it got wrong.
      expect(worst).toBeLessThanOrEqual(result.errorS + 1e-9);
      expect(result.errorS).toBeLessThanOrEqual(DEFAULT_MAX_ERROR_S);
      expectOrderedInsideFile(result.marks, lengthS);
      // Too short to measure a rate: the clock is taken to keep time, and no drift is made up.
      if (lengthS < 10) expect(result.fit).toMatchObject({ rateBasis: 'nominal', driftPpm: 0 });
    },
  );

  it('does the same with the browser giving no piece timecodes at all', () => {
    for (const lengthS of WINDOWS) {
      const sim = simulateCamera({ startedMs: 50_000, startOffsetMs: 200, driftPpm: -120, lengthS, seed: 41 });
      const obs = { ...sim.obs, chunks: sim.obs.chunks.map(({ arrivedMs }) => ({ arrivedMs })) };
      const marks = marksFor(sim);
      const result = accepted(mapWebmMarks(obs, marks));
      expect(worstError(result.marks, marks, sim.mediaAt, lengthS)).toBeLessThanOrEqual(2 * FRAME);
    }
  });

  it.each([1.5, 5, 9.9])('still refuses a second missing from a %f s take, in seconds and not in ppm', (lengthS) => {
    const sim = simulateCamera({ startedMs: 50_000, startOffsetMs: 100, driftPpm: 0, lengthS: lengthS + 1, seed: 52 });
    const marks = marksFor(sim);
    const result = mapWebmMarks({ ...sim.obs, lengthS }, marks);
    expect(result).toMatchObject({ ok: false, reason: 'clocks-disagree' });
    expect(result.ok ? '' : result.detail).toMatch(/file measures .* s, and the time from its first sample to the stop is/);
  });

  it('refuses a file longer than the time it was recorded for, by the same rule', () => {
    const sim = simulateCamera({ startedMs: 50_000, startOffsetMs: 100, driftPpm: 0, lengthS: 5, seed: 53 });
    expect(mapWebmMarks({ ...sim.obs, lengthS: 6 }, marksFor(sim))).toMatchObject({ ok: false, reason: 'clocks-disagree' });
  });

  it('does not turn the start’s error into drift: a frame out over five seconds is not 6,000 ppm', () => {
    const sim = simulateCamera({ startedMs: 50_000, startOffsetMs: 250, driftPpm: 0, lengthS: 5, seed: 54 });
    const result = accepted(mapWebmMarks({ ...firstFrameOut(sim, FRAME), chunks: [] }, marksFor(sim)));
    expect(result.fit).toMatchObject({ rateBasis: 'nominal', driftPpm: 0 });
  });
});

describe('a short voice take, where the readings are too few and too loose to give a slope', () => {
  /** What the engine reads in a take: a reading every few hundred milliseconds, each as late as the page was busy. */
  function sparse(lengthS: number, driftPpm: number, seed: number) {
    const sim = simulateVoice({ driftPpm, lengthS, latencyS: 0.02, seed, firstCapturedMs: 40_000 });
    const next = random(seed);
    const readings = sim.obs.readings
      .filter((_, i) => i % 5 === 4)
      .map((reading) => ({ ...reading, atMs: reading.atMs + (next() * 2 - 1) * 9 }));
    return { sim, obs: { ...sim.obs, readings } };
  }

  it.each(WINDOWS)('puts both cards within two frames in a %f s take', (lengthS) => {
    for (const [seed, driftPpm] of [[61, 120], [62, -120], [63, 0]] as const) {
      const { sim, obs } = sparse(lengthS, driftPpm, seed + Math.round(lengthS));
      const marks: WallMark[] = [
        { id: 'a', startMs: sim.wallAt(0.05), endMs: sim.wallAt(lengthS / 2) },
        { id: 'b', startMs: sim.wallAt(lengthS / 2), endMs: sim.wallAt(lengthS - 0.05) },
      ];
      const result = accepted(mapWavMarks(obs, marks));
      const worst = worstError(result.marks, marks, sim.mediaAt, lengthS);
      expect(worst).toBeLessThanOrEqual(2 * FRAME);
      expect(worst).toBeLessThanOrEqual(result.errorS + 1e-9);
      // Few seconds of loose readings cannot tell a slope from a steady clock, so none is made up.
      if (lengthS < 10) expect(result.fit).toMatchObject({ rateBasis: 'nominal', driftPpm: 0 });
    }
  });

  it('measures the rate once the readings span enough seconds to beat a steady clock', () => {
    const sim = simulateVoice({ driftPpm: 200, lengthS: 60, latencyS: 0.02, seed: 71, firstCapturedMs: 40_000 });
    const result = accepted(mapWavMarks(sim.obs, [{ id: 'a', startMs: sim.wallAt(1), endMs: sim.wallAt(59) }]));
    expect(result.fit.rateBasis).toBe('sample-counts');
    expect(Math.abs(result.fit.driftPpm - 200)).toBeLessThan(50);
  });

  it('does not refuse a clock that is within bounds because its slope was measured a little high', () => {
    // 450 ppm is inside the bound; the slope read off a few seconds of readings can be a hundred more.
    const sim = simulateVoice({ driftPpm: 450, lengthS: 12, latencyS: 0.02, seed: 72, firstCapturedMs: 40_000 });
    const marks = [{ id: 'a', startMs: sim.wallAt(1), endMs: sim.wallAt(11) }];
    const result = accepted(mapWavMarks(sim.obs, marks));
    expect(worstError(result.marks, marks, sim.mediaAt, 12)).toBeLessThanOrEqual(2 * FRAME);
  });
});

describe('a real WebM made by ffmpeg', () => {
  const read = (name: string) => readFileSync(join(process.env.ASTRID_CHECKOUT as string, 'tests/packs/recorder/clock', name));
  const session = JSON.parse(read('session.json').toString('utf8')) as {
    sha256: string;
    startedMs: number;
    startOffsetMs: number;
    driftPpm: number;
    lengthS: number;
    cards: { id: string; wallMs: number; flashS: number }[];
  };

  it('is the file the findings were taken from', () => {
    expect(createHash('sha256').update(read('session.webm')).digest('hex')).toBe(session.sha256);
  });

  it('puts every card where the file shows its white frame', () => {
    const sim = simulateCamera({ ...session, seed: 31 });
    const marks = session.cards.map((card, i) => ({
      id: card.id,
      startMs: card.wallMs,
      endMs: session.cards[i + 1]?.wallMs ?? sim.wallAt(session.lengthS),
    }));
    const result = accepted(mapWebmMarks(sim.obs, marks));
    session.cards.forEach((card, i) => {
      expect(Math.abs(result.marks[i].start - card.flashS)).toBeLessThanOrEqual(FRAME);
    });
    expect(result.marks[result.marks.length - 1].end).toBeLessThanOrEqual(session.lengthS);
    expectOrderedInsideFile(result.marks, session.lengthS);

    const last = session.cards[session.cards.length - 1];
    const naive = (last.wallMs - (sim.obs.firstSampleMs as number)) / 1000;
    expect(Math.abs(naive - last.flashS)).toBeGreaterThan(0.2);
    expect(Math.abs(((session.cards[0].wallMs - (sim.obs.firstSampleMs as number)) / 1000) - session.cards[0].flashS)).toBeLessThanOrEqual(FRAME);
  });
});

it('asks for three frames by default', () => {
  expect(DEFAULT_MAX_ERROR_S).toBeCloseTo(3 * FRAME, 5);
});
