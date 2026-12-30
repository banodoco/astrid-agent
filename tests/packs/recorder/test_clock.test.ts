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
import { simulateCamera, simulateVoice, visits, type Scenario, type Simulation } from './clockSim';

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
