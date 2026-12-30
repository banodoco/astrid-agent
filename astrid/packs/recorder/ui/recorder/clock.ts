/**
 * Clock: turn the moments cards were shown (wall time, `performance.now()`) into
 * seconds inside the finished recording.
 *
 * Why this is not `shown - started`. The file's second 0 is the first sample the
 * browser kept, not the moment `start()` was called: a camera takes up to a
 * second to deliver its first frame. And the file's seconds are counted by the
 * capture clocks (sound card, camera), which run a little fast or slow against
 * the wall clock: 200 ppm is 0.24 s over twenty minutes, several frames. A single
 * offset can be right at the start and wrong at the end, so this module finds
 * two things, where the file starts and how fast its seconds pass, and says how
 * it found them and how far out they can be.
 *
 * Pause is not supported in this version, so the mapping is one straight line:
 * `media = rate * (wall - fileStart)`.
 *
 * ## Short takes
 *
 * A rate can only be measured as well as the window it is measured over. With the
 * first sample known to a frame and the last to the end's lag, a five-second take
 * "measures" a clock that is out by thousands of ppm, which no clock is. So when no
 * run of piece timecodes is long enough, and the window is too short for the
 * measured rate to be better than {@link MAX_DRIFT_PPM}, the seconds pass at the wall
 * clock's rate (`rateBasis: 'nominal'`: at most 500 ppm out, which is 5 ms in ten
 * seconds) and the marks hang from the first sample. A file that is not the length of
 * its window, by more than the start's error, the end's lag and that much drift, is
 * still refused, in seconds: a missing second in a six-second take is not drift. A
 * voice take is the same: its second is a sample count, so only where the count began
 * is found from the readings when they are too close together to give a slope.
 *
 * ## What the engine collects
 *
 * Every time is `performance.now()` in milliseconds, read as the first
 * statement of the handler or the line named, and nothing else is used.
 *
 * Camera recordings (WebM), {@link WebmObservations}:
 *
 * - `startedMs`: read on the line BEFORE `recorder.start(timeslice)`. Nothing
 *   captured before that line can be in the file, so it is a hard earliest
 *   moment for the file's start. Always available. Without it, nothing here
 *   works and the engine has a bug.
 * - `firstSampleMs`: the wall moment of the first sample the file holds, read
 *   from a tap on the same stream: the `captureTime` that
 *   `requestVideoFrameCallback` gives for the first frame delivered at or after
 *   `startedMs`, in the same clock as `performance.now()`. If an audio tap also
 *   sees the first sample, give the EARLIER of the two, since the file starts
 *   with whichever track starts first. Strongest evidence of the start; error
 *   one frame, because the recorder may have taken the neighbouring frame. A
 *   browser without `captureTime` (Safari, Firefox) or a preview that is not
 *   painting gives nothing: leave it out, and the start comes from `chunks`
 *   (looser) or from the recording window alone (loosest).
 * - `chunks`: one entry per `dataavailable`, in arrival order, including the
 *   last one that `stop()` flushes. `arrivedMs` is read first thing in the
 *   handler; `timecodeMs` is `event.timecode` (Chromium: media milliseconds of
 *   the start of that piece). Use a timeslice of one second so a long take has
 *   hundreds. Chunks give the RATE of the file's clock against the wall clock
 *   with very small error (hundreds of readings average their jitter away), and
 *   a hard latest moment for the file's start. If the browser gives no
 *   `timecode` (Firefox, Safari), leave `timecodeMs` out of every entry; the
 *   rate then comes from the final length alone.
 * - `endMs`: read on the line BEFORE `recorder.stop()`. The last sample in the
 *   file was captured at or before it, and at most {@link END_LAG_S} earlier.
 * - `lengthS`: the length MEASURED from the finished file (the repaired WebM's
 *   duration, or by playing it to the end), never summed from wall clocks or
 *   chunk times. It is the other half of the rate when `chunks` has no
 *   timecodes, and it catches a file that does not match what was observed. If
 *   it cannot be measured, there is nothing to map into: the engine keeps the
 *   take without marks and says the cards could not be matched.
 * - `frameS`: one frame in seconds, from the camera track's
 *   `getSettings().frameRate`. If the browser does not report it, pass 1/15, the
 *   slowest rate Astrid accepts, so the claimed error is the larger one.
 *
 * Voice-only recordings (WAV), {@link WavObservations}: the engine writes the
 * file itself from the samples it counts, so the file's second is exactly
 * `samples / sampleRate`. It reads the counter against the wall clock:
 *
 * - `readings`: `{atMs, samples}`, `samples` being the total written to the file
 *   when the block was appended. Take one at the first block, one every block or
 *   every quarter second, one when a card changes and one at stop. They need no
 *   timecodes and no browser support beyond the worklet itself.
 * - `sampleRate`, `totalSamples`: the context's rate and the count in the final
 *   file; the length is `totalSamples / sampleRate` ({@link wavLengthSeconds}).
 * - `latencyS`: how long a sample takes from the microphone to the counter,
 *   `audioContext.baseLatency` plus the track's `getSettings().latency` when it
 *   has one. `null` if unknown; the claimed error then includes
 *   {@link UNKNOWN_LATENCY_S}.
 *
 * ## What comes back
 *
 * The marks in media seconds, kept inside `[0, length]`, in order and never
 * overlapping; or a refusal. A result always says how it was obtained (`fit`)
 * and how far out any mark may be (`errorS`). A result whose error is above
 * `maxErrorS` is refused rather than returned: a guess never looks like a
 * measurement.
 */

const MS = 1000;

/** The error above which a result is refused unless the caller allows more: three frames at 30 fps. */
export const DEFAULT_MAX_ERROR_S = 0.1;
/** Assumed most the file's last sample can lag `stop()`: a frame, the encoder's flush and the event hop. */
export const END_LAG_S = 0.1;
/** Capture clocks that differ from the wall clock by more than this are not clocks: the observations are wrong. */
export const MAX_DRIFT_PPM = 500;
/** How far, beyond the start's own error, the observations may disagree with the measured length before the file is not trusted. */
export const DISAGREE_S = 0.25;
/** Assumed microphone-to-counter delay when the engine could not read it. */
export const UNKNOWN_LATENCY_S = 0.03;
const KNOWN_LATENCY_S = 0.005;

const MIN_CHUNK_PINS = 9;
const MIN_CHUNK_SPAN_MS = 10_000;
/** Jitter below this is a rounded clock, not a measurement. */
const JITTER_FLOOR = 0.5;

export interface Chunk {
  readonly arrivedMs: number;
  readonly timecodeMs?: number;
}

export interface WebmObservations {
  readonly startedMs: number;
  readonly firstSampleMs?: number;
  readonly chunks: readonly Chunk[];
  readonly endMs: number;
  readonly lengthS: number;
  readonly frameS: number;
}

export interface Reading {
  readonly atMs: number;
  readonly samples: number;
}

export interface WavObservations {
  readonly readings: readonly Reading[];
  readonly sampleRate: number;
  readonly totalSamples: number;
  readonly latencyS: number | null;
}

/** One card visit in wall time: shown at `startMs`, replaced or stopped at `endMs`. */
export interface WallMark {
  readonly id: string;
  readonly startMs: number;
  readonly endMs: number;
}

/** The same visit in seconds of the file. `clipped` is true when it had to be moved inside the file. */
export interface MediaMark {
  readonly id: string;
  readonly start: number;
  readonly end: number;
  readonly clipped: boolean;
}

/** How the file's start and rate were found. */
export interface ClockFit {
  readonly startBasis: 'first-sample' | 'chunk-bounds' | 'recording-window' | 'sample-counts';
  readonly rateBasis: 'chunk-timecodes' | 'final-length' | 'nominal' | 'recording-window' | 'sample-counts';
  /** Wall moment of media second 0. */
  readonly fileStartMs: number;
  /** Media seconds per wall second, minus one, in millionths. */
  readonly driftPpm: number;
}

export type ClockRefusal =
  | 'no-length'
  | 'bad-observations'
  | 'bad-marks'
  | 'clocks-disagree'
  | 'not-precise-enough';

export type ClockResult =
  | {
      readonly ok: true;
      readonly marks: readonly MediaMark[];
      readonly fit: ClockFit;
      /** No mark is further from the truth than this, in seconds. */
      readonly errorS: number;
    }
  | {
      readonly ok: false;
      readonly reason: ClockRefusal;
      readonly detail: string;
      /** For `not-precise-enough`: the error the best evidence would have given. */
      readonly errorS?: number;
    };

export function wavLengthSeconds(totalSamples: number, sampleRate: number): number {
  return totalSamples / sampleRate;
}

const refuse = (reason: ClockRefusal, detail: string, errorS?: number): ClockResult => ({
  ok: false,
  reason,
  detail,
  ...(errorS === undefined ? {} : { errorS }),
});

const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

/** Camera take: where the file starts and how fast its seconds pass, then every mark. */
export function mapWebmMarks(
  obs: WebmObservations,
  marks: readonly WallMark[],
  maxErrorS: number = DEFAULT_MAX_ERROR_S,
): ClockResult {
  const { startedMs, endMs, lengthS, frameS } = obs;
  if (!finite(lengthS) || lengthS <= 0) return refuse('no-length', 'The recording has no measured length.');
  if (![startedMs, endMs, frameS].every(finite) || endMs <= startedMs || frameS <= 0) {
    return refuse('bad-observations', 'The start, end and frame time must be numbers, with the end after the start.');
  }
  const problem = markProblem(marks);
  if (problem) return refuse('bad-marks', problem);

  const maxDrift = MAX_DRIFT_PPM * 1e-6;
  const chunkRate = fitChunks(obs);
  const hasFirst = finite(obs.firstSampleMs);
  let startMs!: number;
  let startErrorS!: number;
  let rate!: number;
  let rateErrorS!: number;
  let startBasis!: ClockFit['startBasis'];
  let rateBasis!: ClockFit['rateBasis'];

  if (hasFirst) {
    startMs = obs.firstSampleMs as number;
    if (startMs < startedMs - frameS * MS || startMs >= endMs) {
      return refuse('clocks-disagree', 'The first sample is outside the recording.');
    }
    startErrorS = frameS;
    startBasis = 'first-sample';
  }

  if (chunkRate) {
    rate = chunkRate.rate;
    rateErrorS = chunkRate.errorS;
    rateBasis = 'chunk-timecodes';
    if (!hasFirst) {
      // The file cannot start before `start()` was called, and cannot start so late that
      // its first piece, or its end, had already arrived or been captured.
      const latest = Math.min(chunkRate.latestStartMs, endMs - (lengthS / rate) * MS);
      if (latest < startedMs - 20) {
        return refuse('clocks-disagree', 'The pieces arrived before the file could have held them.');
      }
      const hi = Math.max(latest, startedMs);
      startMs = (startedMs + hi) / 2;
      startErrorS = (hi - startedMs) / (2 * MS);
      startBasis = 'chunk-bounds';
    }
  } else if (hasFirst) {
    // From the first sample to the stop, less half the allowance for the last sample's lag.
    const windowS = (endMs - (END_LAG_S * MS) / 2 - startMs) / MS;
    // What a rate measured over this window could be out by: the start's error and the end's lag over its length.
    const measuredErrorS = startErrorS + END_LAG_S / 2;
    if (windowS > 0 && measuredErrorS / windowS <= maxDrift) {
      // One long baseline from the start to the stop: the end's lag is the error.
      rate = lengthS / windowS;
      rateErrorS = END_LAG_S / 2;
      rateBasis = 'final-length';
    } else {
      // A window this short cannot measure a rate better than a clock can be assumed to keep it:
      // the first sample's error over a few seconds is a bigger "drift" than any clock has.
      // The seconds pass at the wall clock's rate, to within the most a clock may be out by.
      // What is still refused is a file that is not the length of the time it was recorded
      // for, by more than the start, the end's lag and that drift can explain.
      const room = measuredErrorS + maxDrift * Math.max(windowS, 0);
      if (!(Math.abs(lengthS - windowS) <= room)) {
        return refuse(
          'clocks-disagree',
          `The file measures ${lengthS.toFixed(2)} s, and the time from its first sample to the stop is ${windowS.toFixed(2)} s.`,
        );
      }
      rate = 1;
      rateErrorS = maxDrift * Math.max(windowS, 0);
      rateBasis = 'nominal';
    }
  } else {
    // Only the recording window. The file lies somewhere inside it; the slack is the error,
    // with room for the clocks running apart over the whole length.
    const slackS = Math.max(0, (endMs - startedMs) / MS - lengthS);
    if ((endMs - startedMs) / MS < lengthS * (1 - maxDrift) - END_LAG_S) {
      return refuse('clocks-disagree', 'The file is longer than the time the recording took.');
    }
    startMs = startedMs + (slackS * MS) / 2;
    startErrorS = (slackS + lengthS * maxDrift) / 2;
    rate = 1;
    rateErrorS = 0;
    startBasis = 'recording-window';
    rateBasis = 'recording-window';
  }

  if (Math.abs(rate - 1) > maxDrift) {
    return refuse('clocks-disagree', `The file's clock runs ${Math.round((rate - 1) * 1e6)} ppm from the wall clock.`);
  }
  if (rateBasis === 'chunk-timecodes') {
    const predictedEnd = (rate * (endMs - (END_LAG_S * MS) / 2 - startMs)) / MS;
    if (Math.abs(predictedEnd - lengthS) > DISAGREE_S + startErrorS) {
      return refuse(
        'clocks-disagree',
        `The pieces put the end at ${predictedEnd.toFixed(2)} s, the file measures ${lengthS.toFixed(2)} s.`,
      );
    }
  }

  const fit: ClockFit = { startBasis, rateBasis, fileStartMs: startMs, driftPpm: (rate - 1) * 1e6 };
  return finish(marks, (wallMs) => (rate * (wallMs - startMs)) / MS, lengthS, fit, startErrorS + rateErrorS, maxErrorS);
}

/** Voice-only take: the file's second is a sample count, read against the wall clock. */
export function mapWavMarks(
  obs: WavObservations,
  marks: readonly WallMark[],
  maxErrorS: number = DEFAULT_MAX_ERROR_S,
): ClockResult {
  const { readings, sampleRate, totalSamples, latencyS } = obs;
  if (!finite(totalSamples) || !finite(sampleRate) || totalSamples <= 0 || sampleRate <= 0) {
    return refuse('no-length', 'The recording has no samples.');
  }
  const lengthS = wavLengthSeconds(totalSamples, sampleRate);
  const ordered = readings.every(
    (r, i) =>
      finite(r.atMs) && finite(r.samples) && (i === 0 || (r.atMs > readings[i - 1].atMs && r.samples >= readings[i - 1].samples)),
  );
  if (readings.length < 2 || !ordered || readings[readings.length - 1].samples > totalSamples) {
    return refuse('bad-observations', 'Readings must be two or more, in order, and none past the final count.');
  }
  const problem = markProblem(marks);
  if (problem) return refuse('bad-marks', problem);

  const origin = readings[0].atMs;
  const points = readings.map((r) => [r.atMs - origin, (r.samples / sampleRate) * MS] as const);
  const spanMs = points[points.length - 1][0];
  const line = fitLine(points);
  const maxDrift = MAX_DRIFT_PPM * 1e-6;
  // A card shown at wall `w` is in the sample that reaches the counter `latency` later.
  const shiftMs = (latencyS ?? 0) * MS;
  const latencyErrorS = latencyS === null ? UNKNOWN_LATENCY_S : KNOWN_LATENCY_S;

  if (3 * line.slopeError > maxDrift) {
    // The readings are too few seconds apart for their slope to be told from a steady clock.
    // The file's second is the sample count whatever the wall clock says, so only where the
    // count began has to be found: the middle of how far each reading is ahead of the wall clock.
    const ahead = points.map(([x, y]) => y - x);
    const centre = median(ahead);
    // Few readings make the usual spread (the median's) look like nothing at all, so the body of
    // them, all but the outer tenth at each end, is what the middle is claimed to be good to.
    const sorted = [...ahead].sort((x, y) => x - y);
    const body = (sorted[Math.ceil(0.9 * (sorted.length - 1))] - sorted[Math.floor(0.1 * (sorted.length - 1))]) / 2;
    const spread = Math.max(JITTER_FLOOR, 1.4826 * median(ahead.map((a) => Math.abs(a - centre))), body);
    const nominal: ClockFit = {
      startBasis: 'sample-counts',
      rateBasis: 'nominal',
      fileStartMs: origin - centre - shiftMs,
      driftPpm: 0,
    };
    const nominalErrorS = (3 * spread) / MS + latencyErrorS + (maxDrift * spanMs) / MS;
    return finish(marks, (wallMs) => (wallMs + shiftMs - origin + centre) / MS, lengthS, nominal, nominalErrorS, maxErrorS);
  }

  const rate = line.slope;
  // A slope is measured, and noise moves it: only what that noise cannot explain is a clock out of bounds.
  if (Math.abs(rate - 1) - 3 * line.slopeError > maxDrift) {
    return refuse('clocks-disagree', `The sample counter runs ${Math.round((rate - 1) * 1e6)} ppm from the wall clock.`);
  }
  const mediaS = (wallMs: number) => line.at(wallMs + shiftMs - origin) / MS;
  const errorS = (3 * line.sigma) / MS + latencyErrorS + (3 * line.slopeError * spanMs) / MS;
  const fit: ClockFit = {
    startBasis: 'sample-counts',
    rateBasis: 'sample-counts',
    fileStartMs: origin + (0 - line.at(0)) / rate - shiftMs,
    driftPpm: (rate - 1) * 1e6,
  };
  return finish(marks, mediaS, lengthS, fit, errorS, maxErrorS);
}

function markProblem(marks: readonly WallMark[]): string | null {
  let previousEnd = -Infinity;
  for (const mark of marks) {
    if (!finite(mark.startMs) || !finite(mark.endMs) || mark.endMs < mark.startMs) {
      return `Card ${mark.id} has no usable times.`;
    }
    if (mark.startMs < previousEnd) return `Card ${mark.id} starts before the one before it ended.`;
    previousEnd = mark.endMs;
  }
  return null;
}

function finish(
  marks: readonly WallMark[],
  mediaS: (wallMs: number) => number,
  lengthS: number,
  fit: ClockFit,
  errorS: number,
  maxErrorS: number,
): ClockResult {
  if (errorS > maxErrorS) {
    return refuse(
      'not-precise-enough',
      `The evidence places a mark to within ${errorS.toFixed(3)} s, and ${maxErrorS.toFixed(3)} s was asked for.`,
      errorS,
    );
  }
  const place = (seconds: number) => Math.min(lengthS, Math.max(0, Math.round(seconds * MS) / MS));
  return {
    ok: true,
    fit,
    errorS,
    marks: marks.map((mark) => {
      const start = mediaS(mark.startMs);
      const end = mediaS(mark.endMs);
      return {
        id: mark.id,
        start: place(start),
        end: place(end),
        clipped: start < 0 || end > lengthS || start > lengthS || end < 0,
      };
    }),
  };
}

/**
 * Chunks as readings of the file's clock: each piece's arrival, against the media
 * time its last byte ends at (the next piece's start). The last piece has no
 * successor and arrives after `stop()`, so it only supplies that end. Returns
 * null when the browser gave no usable timecodes or too few pieces.
 */
function fitChunks(obs: WebmObservations): { rate: number; errorS: number; latestStartMs: number } | null {
  const { chunks, startedMs } = obs;
  // The last piece only gives its timecode: its arrival is after `stop()` and is not read.
  const timed = chunks.every(
    (c, i) =>
      finite(c.timecodeMs) &&
      (i === 0 || c.timecodeMs > (chunks[i - 1].timecodeMs as number)) &&
      (i === chunks.length - 1 || (finite(c.arrivedMs) && (i === 0 || c.arrivedMs > chunks[i - 1].arrivedMs))),
  );
  if (!timed || chunks.length < MIN_CHUNK_PINS + 1) return null;
  const first = chunks[0].timecodeMs!;
  const pins = chunks.slice(0, -1).map((c, i) => [c.arrivedMs - startedMs, chunks[i + 1].timecodeMs! - first] as const);
  const span = pins[pins.length - 1][0] - pins[0][0];
  if (span < MIN_CHUNK_SPAN_MS) return null;
  const line = fitLine(pins);
  // A piece cannot arrive before its last media second was captured: so no later than the earliest arrival less its media time.
  const latestStartMs = Math.min(...pins.map(([x, y]) => x - y / line.slope)) + startedMs;
  return { rate: line.slope, errorS: (3 * line.slopeError * span) / MS, latestStartMs };
}

interface Line {
  readonly slope: number;
  readonly at: (x: number) => number;
  /** Spread of the points about the line, in y units. */
  readonly sigma: number;
  readonly slopeError: number;
}

/**
 * Least-squares line through (x, y) points, refitted without points further than
 * three robust spreads from it: a stalled event loop delays one reading, and
 * must not move the line. Keep x small (relative to a recording start).
 */
function fitLine(points: ReadonlyArray<readonly [number, number]>): Line {
  let kept = points;
  let line = leastSquares(kept);
  for (let pass = 0; pass < 4; pass++) {
    const residuals = kept.map(([x, y]) => y - line.at(x));
    const centre = median(residuals);
    const spread = Math.max(JITTER_FLOOR, 1.4826 * median(residuals.map((r) => Math.abs(r - centre))));
    const next = kept.filter(([x, y]) => Math.abs(y - line.at(x) - centre) <= 3 * spread);
    if (next.length === kept.length || next.length < 2) break;
    kept = next;
    line = leastSquares(kept);
  }
  return line;
}

function leastSquares(points: ReadonlyArray<readonly [number, number]>): Line {
  const n = points.length;
  const mx = points.reduce((s, p) => s + p[0], 0) / n;
  const my = points.reduce((s, p) => s + p[1], 0) / n;
  const sxx = points.reduce((s, p) => s + (p[0] - mx) ** 2, 0);
  const slope = points.reduce((s, p) => s + (p[0] - mx) * (p[1] - my), 0) / sxx;
  const at = (x: number) => my + slope * (x - mx);
  const sse = points.reduce((s, p) => s + (p[1] - at(p[0])) ** 2, 0);
  const sigma = Math.max(JITTER_FLOOR, Math.sqrt(sse / Math.max(1, n - 2)));
  return { slope, at, sigma, slopeError: sigma / Math.sqrt(sxx) };
}

function median(values: readonly number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}
